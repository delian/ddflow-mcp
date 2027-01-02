"""Bug B542ea15064: `ddflow config KEY VALUE [--approval ID]` run in a linked worktree wrote
the PRIMARY checkout's `.ddflow/config.toml`, left the worktree's tracked copy alone, spent the
single-use approval and did not name the file it wrote.

The committed layer reaches the project through the caller's branch, so it is written in the
checkout the command runs in; the machine-local layer stays the primary's shared one. An
approval binds the checkout it was asked for, and is not spent on a write that is refused.
Every guard on an agent's edit holds in a worktree exactly as in the primary."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git_quiet

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services import configwrite as CW
from ddflow.services.approvals import class_states as APCS
from ddflow.surfaces import mcp

OK, FAILED, REFUSED = 0, 1, 3
KEY = "gates.task_pipeline"
LOOSE = "implement,merge"  # drops unit_tests from the shipped pipeline: an operator's change
SEED = "[review]\nmax_rounds = 4\n"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    """An adopted project whose committed config is tracked, so a worktree has its own copy."""
    assert run_cli(repo, "init")[0] == OK
    _committed(repo).write_text(SEED, "utf-8")
    git_quiet(repo, "add", "-f", ".ddflow/config.toml", ".gitattributes")
    git_quiet(repo, "commit", "-qm", "config")
    return repo


@pytest.fixture
def tree(proj):
    """A linked worktree of ``proj``, as `ddflow claim` makes for an item."""
    path = proj.parent / "lane"
    git_quiet(proj, "worktree", "add", "-q", "-b", "lane", str(path))
    return path


def _committed(root: Path) -> Path:
    return root / ".ddflow" / "config.toml"


def _data(root: Path) -> dict:
    return tomllib.loads(_committed(root).read_text("utf-8"))


def _asks(repo):
    return asks_of(fold(EventLog(repo, "probe").read_all(), strict=False))


def _spend(where, approval, *, key=KEY, value=LOOSE, agent="bot"):
    return run_cli(where, "config", "--set", key, value, "--approval", approval, agent=agent)


def _request(where, **kw) -> str:
    code, _o, err = _spend(where, "request", **kw)
    assert code == REFUSED, err
    return re.search(r"approval (Q[0-9a-f]+)", err)[1]


def _answer(repo, ask_id):
    digest = _asks(repo)[ask_id]["digest"]
    code, _o, err = run_cli(repo, "approvals", "approve", ask_id, "--digest", digest[:12])
    assert code == OK, err


def _unspent(repo, ask_id) -> bool:
    return not _asks(repo)[ask_id]["consumed"]


# -- where the committed layer is written ------------------------------------------------


def test_a_committed_write_in_a_linked_worktree_lands_in_that_worktree(proj, tree):
    code, out, err = run_cli(tree, "config", "--set", "lease.ttl_s", "77")
    assert code == OK, out + err
    assert _data(tree)["lease"]["ttl_s"] == 77
    assert _committed(proj).read_text("utf-8") == SEED, "the primary's file was written"
    assert str(_committed(tree).resolve()) in out, f"the file written is not named: {out!r}"


def test_the_primary_checkout_still_writes_its_own_file(proj, tree):
    code, out, err = run_cli(proj, "config", "--set", "lease.ttl_s", "77")
    assert code == OK, out + err
    assert _data(proj)["lease"]["ttl_s"] == 77
    assert _committed(tree).read_text("utf-8") == SEED
    assert str(_committed(proj).resolve()) in out


def test_an_append_in_a_linked_worktree_lands_in_that_worktree(proj, tree):
    code, out, err = run_cli(tree, "config", "--append-toml", "[lease]\nttl_s = 77\n")
    assert code == OK, out + err
    assert _data(tree)["lease"]["ttl_s"] == 77
    assert _committed(proj).read_text("utf-8") == SEED
    assert str(_committed(tree).resolve()) in out


def test_a_machine_local_key_from_a_worktree_stays_in_the_shared_local_layer(proj, tree):
    """The machine-local layer is one per machine, read from the primary by every lane."""
    code, out, err = run_cli(tree, "config", "--set", "schedule.max_parallel_tasks", "3")
    assert code == OK, out + err
    local = proj / ".ddflow" / "local" / "config.toml"
    assert tomllib.loads(local.read_text("utf-8"))["schedule"]["max_parallel_tasks"] == 3
    assert not (tree / ".ddflow" / "local" / "config.toml").exists()
    assert _committed(tree).read_text("utf-8") == SEED


def test_the_mcp_route_writes_the_checkout_it_was_called_from(proj, tree):
    reply = mcp.Server(proj, called_from=tree).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_configure",
                "arguments": {"set": "lease.ttl_s", "value": "77"},
            },
        }
    )
    assert reply["result"]["_meta"]["exit"] == OK, reply
    assert _data(tree)["lease"]["ttl_s"] == 77
    assert _committed(proj).read_text("utf-8") == SEED
    assert str(_committed(tree).resolve()) in str(reply)


# -- the approval --------------------------------------------------------------------------


def test_an_approval_spent_in_a_worktree_writes_the_worktree_and_names_the_file(proj, tree):
    ask = _request(tree)
    _answer(proj, ask)
    code, out, err = _spend(tree, ask)
    assert code == OK, out + err
    assert _data(tree)["gates"]["task_pipeline"] == LOOSE
    assert _committed(proj).read_text("utf-8") == SEED, "the primary's file was written"
    assert str(_committed(tree).resolve()) in out, f"the file written is not named: {out!r}"
    assert not _unspent(proj, ask)


def test_an_approval_for_a_worktree_is_not_spent_in_the_primary(proj, tree):
    ask = _request(tree)
    _answer(proj, ask)
    code, out, err = _spend(proj, ask)
    assert code == REFUSED, out + err
    assert _committed(proj).read_text("utf-8") == SEED
    assert _committed(tree).read_text("utf-8") == SEED
    assert _unspent(proj, ask), "the approval was spent on a write that did not land"
    # It is still good for the checkout it was asked for.
    assert _spend(tree, ask)[0] == OK
    assert _data(tree)["gates"]["task_pipeline"] == LOOSE


def test_an_approval_for_the_primary_is_not_spent_in_a_worktree(proj, tree):
    ask = _request(proj)
    _answer(proj, ask)
    code, out, err = _spend(tree, ask)
    assert code == REFUSED, out + err
    assert _committed(tree).read_text("utf-8") == SEED
    assert _unspent(proj, ask)
    assert _spend(proj, ask)[0] == OK
    assert _data(proj)["gates"]["task_pipeline"] == LOOSE


def test_the_request_names_the_checkout_it_binds(proj, tree):
    ask = _request(tree)
    code, out, err = run_cli(proj, "approvals", "show", ask)
    assert code == OK, err
    assert W.store_path(proj, tree) in out, out


def test_the_digest_binds_the_checkout_and_the_primary_digest_is_unchanged():
    primary = APCS.config_set_state("a.b", "1", "file")
    assert APCS.config_set_state("a.b", "1", "file", tree="") == primary
    one = APCS.config_set_state("a.b", "1", "file", tree="../lane")
    other = APCS.config_set_state("a.b", "1", "file", tree="../other")
    assert len({primary, one, other}) == 3


def test_an_approval_is_not_spent_on_a_write_that_is_refused(proj, tree):
    """The write is judged before the approval is spent: a refused write leaves it unspent."""
    ask = _request(tree)
    _answer(proj, ask)
    broken = SEED + "<<<<<<< ours\n"
    _committed(tree).write_text(broken, "utf-8")
    code, out, err = _spend(tree, ask)
    assert code != OK, out + err
    assert _committed(tree).read_text("utf-8") == broken
    assert _unspent(proj, ask), "the approval was spent on a write that did not land"
    _committed(tree).write_text(SEED, "utf-8")
    assert _spend(tree, ask)[0] == OK
    assert _data(tree)["gates"]["task_pipeline"] == LOOSE


def test_no_request_is_filed_for_a_write_that_could_never_land(proj, tree):
    before = set(_asks(proj))
    code, _o, err = _spend(tree, "request", key="review.max_rounds", value="banana")
    assert code != OK, err
    assert set(_asks(proj)) == before, "the operator was asked to approve an invalid write"


# -- the guards hold in a worktree as in the primary --------------------------------------


@pytest.mark.parametrize("where", ["primary", "worktree"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("review.max_rounds", "1"),
        ("approvals.policy", '["skip_exhausted_rounds_triaged"]'),
        ("approvals.auto_approve_after_retries", "1"),
        (KEY, LOOSE),
    ],
)
def test_an_agent_needs_the_operator_for_a_guarded_edit_in_either_checkout(
    proj, tree, where, key, value
):
    root = proj if where == "primary" else tree
    code, out, err = run_cli(root, "config", "--set", key, value, agent="bot")
    assert code == REFUSED, out + err
    assert "needs the operator" in err or "need a person's approval" in err, err
    assert _committed(proj).read_text("utf-8") == SEED
    assert _committed(tree).read_text("utf-8") == SEED


@pytest.mark.parametrize("where", ["primary", "worktree"])
def test_an_agent_append_cannot_lower_the_round_cap_in_either_checkout(proj, tree, where):
    root = proj if where == "primary" else tree
    code, out, err = run_cli(
        root, "config", "--append-toml", "[approvals]\npolicy = []\n", agent="bot"
    )
    assert code == REFUSED, out + err
    assert _committed(root).read_text("utf-8") == SEED


def test_the_writer_judges_a_worktree_write_as_it_judges_the_primary(proj, tree):
    """`apply_edit` with ``tree``: the same refusal, and nothing written anywhere."""
    edit = CW.SetPairs([("review.max_rounds", CW.Spelled("1"))])
    in_primary = CW.apply_edit(proj, edit, person=False, agent="bot")
    in_tree = CW.apply_edit(proj, edit, person=False, agent="bot", tree=tree)
    assert isinstance(in_primary.error, CW.KeyRefused)
    assert isinstance(in_tree.error, CW.KeyRefused)
    assert "review.max_rounds" in in_tree.error
    assert _committed(tree).read_text("utf-8") == SEED
    free = CW.apply_edit(
        proj, CW.SetPairs([("lease.ttl_s", CW.Spelled("77"))]), agent="bot", tree=tree
    )
    assert free.error == "" and free.path == _committed(tree)
    assert _data(tree)["lease"]["ttl_s"] == 77
    assert _committed(proj).read_text("utf-8") == SEED


@pytest.mark.parametrize("where", ["primary", "worktree"])
def test_an_agent_cannot_write_a_command_reviewer_in_either_checkout(proj, tree, where):
    """Reviewer trust is judged on the file being written, not on the primary's copy."""
    root = proj if where == "primary" else tree
    block = '[[reviewer]]\nname = "sly"\nkind = "command"\ncommand = "true"\ngates = ["critic"]\n'
    code, out, err = run_cli(root, "config", "--append-toml", block, agent="bot")
    assert code != OK, out + err
    assert "command-capable" in err, err
    assert _committed(root).read_text("utf-8") == SEED


SLY = '[[reviewer]]\nname = "sly"\nkind = "command"\ncommand = "true"\ngates = ["critic"]\n'


@pytest.mark.parametrize("where", ["primary", "worktree"])
def test_no_request_is_filed_for_a_command_reviewer_an_agent_may_never_write(proj, tree, where):
    """Reviewer trust refuses an agent's command reviewer whatever the operator approved: the
    preflight says so, instead of asking a person and then spending the answer on nothing."""
    root = proj if where == "primary" else tree
    before = set(_asks(proj))
    code, out, err = run_cli(
        root, "config", "--append-toml", SLY, "--approval", "request", agent="bot"
    )
    assert code != OK, out + err
    assert "command-capable" in err, err
    assert set(_asks(proj)) == before
    assert _committed(root).read_text("utf-8") == SEED


@pytest.mark.parametrize("layer", ["file", "local"])
def test_a_dry_run_judges_reviewer_trust_without_writing(proj, tree, layer):
    """The dry run an approval is preflighted with refuses what the write would, on every
    layer, with a file that does not exist yet too, and leaves nothing on disk."""
    target = tree if layer == "file" else None
    path = _committed(tree) if layer == "file" else proj / ".ddflow" / "local" / "config.toml"
    before = path.read_text("utf-8") if path.exists() else None
    dry = CW.apply_edit(
        proj, CW.AppendText(SLY), layer=layer, approved=True, agent="bot", tree=target, dry_run=True
    )
    assert isinstance(dry.error, CW.ReviewerRefusal), dry
    assert (path.read_text("utf-8") if path.exists() else None) == before
    real = CW.apply_edit(
        proj, CW.AppendText(SLY), layer=layer, approved=True, agent="bot", tree=target
    )
    assert isinstance(real.error, CW.ReviewerRefusal)
    assert str(real.error) == str(dry.error), "the dry run and the write disagree"
    # A person's dry run of the same block is not refused: the judgement is the write's own.
    person = CW.apply_edit(
        proj, CW.AppendText(SLY), layer=layer, person=True, tree=target, dry_run=True
    )
    assert person.error == "", person


def test_a_reviewers_family_is_resolved_from_the_checkout_being_written(proj, tree):
    """The digest recorded for a tool-written reviewer is the one it has once the branch
    lands: its implicit family comes from the worktree's `[agent].families`, not the primary's."""
    from ddflow.services import reviewer_trust as RT
    from ddflow.services.review import load_reviewers

    _committed(tree).write_text(SEED + '[agent.families]\ninhouse = "acme"\n', "utf-8")
    block = (
        '[[reviewer]]\nname = "ours"\nmodel = "inhouse-1"\n'
        'base_url = "http://127.0.0.1:1/v1"\ngates = ["critic"]\n'
    )
    res = CW.apply_edit(proj, CW.AppendText(block), agent="bot", tree=tree)
    assert res.error == "", res
    written = RT.snapshot(proj, committed=tree)["ours"].digest
    events = [e for e in EventLog(proj, "probe").read_all() if e.kind == "reviewer.configured"]
    assert [e.data["digest"] for e in events] == [written]
    # Landed: the primary holds the same committed file, and loads the same identity.
    _committed(proj).write_text(_committed(tree).read_text("utf-8"), "utf-8")
    assert RT.snapshot(proj)["ours"].digest == written
    assert {r.name: r.family for r in load_reviewers(proj)}["ours"] == "acme"


def test_a_dry_run_and_the_write_agree_on_a_config_file_that_does_not_exist_yet(repo):
    """A first committed config with a reviewer naming `api_key_file`: the shared-key-file
    check reads the pending text as it will read the file, so the dry run refuses too
    (bug B2beecb7f6e) and no approval is asked for or spent on it."""
    assert run_cli(repo, "init")[0] == OK
    _committed(repo).unlink(missing_ok=True)
    block = (
        '[[reviewer]]\nname = "keyed"\nmodel = "m"\nbase_url = "http://127.0.0.1:1/v1"\n'
        'api_key_file = "/nowhere/key"\ngates = ["critic"]\n'
    )
    dry = CW.apply_edit(repo, CW.AppendText(block), approved=True, agent="bot", dry_run=True)
    assert dry.error, "the dry run passed a write the real one refuses"
    assert not _committed(repo).exists()
    real = CW.apply_edit(repo, CW.AppendText(block), approved=True, agent="bot")
    assert real.error and not _committed(repo).exists()
    # Through the door: a document that is not reviewer-only goes to the committed layer.
    before = set(_asks(repo))
    mixed = "[lease]\nttl_s = 77\n" + block
    code, out, err = run_cli(
        repo, "config", "--append-toml", mixed, "--approval", "request", agent="bot"
    )
    assert code != OK, out + err
    assert "do not load after this write" in err, err
    assert set(_asks(repo)) == before and not _committed(repo).exists()


def test_a_newer_reviewer_field_in_a_worktree_does_not_refuse_an_unrelated_write(
    proj, tree, monkeypatch
):
    """Reviewer blocks are strict only in the tree the running code came from: a linked
    worktree's file may be newer than the code, as `Config.load` already allows."""
    from ddflow.services.review import model as RM

    monkeypatch.setattr(RM, "_is_code_tree", lambda p: Path(p).resolve() == proj.resolve())
    newer = (
        '[[reviewer]]\nname = "next"\nmodel = "m"\nbase_url = "http://127.0.0.1:1/v1"\n'
        'gates = ["critic"]\nknob_of_a_later_release = 1\n'
    )
    _committed(tree).write_text(SEED + newer, "utf-8")
    edit = CW.SetPairs([("lease.ttl_s", CW.Spelled("77"))])
    res = CW.apply_edit(proj, edit, agent="bot", tree=tree)
    assert res.error == "", res
    assert _data(tree)["lease"]["ttl_s"] == 77
    # The code's own tree stays strict: there an unknown field can only be a typo.
    _committed(proj).write_text(SEED + newer, "utf-8")
    assert CW.apply_edit(proj, edit, agent="bot").error
