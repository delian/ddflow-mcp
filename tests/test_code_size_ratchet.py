"""The package's Python source may only shrink, unless a change says why it grows.

The rule and the way to raise it on purpose: `ddflow/services/codesize/size.py`. By hand:
`scripts/ci/code-size check`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.adapters import git as G
from ddflow.services.codesize import size

ROOT = Path(__file__).resolve().parents[1]
#: Its input is every source file, so no import closure can select it.
ALWAYS = True


def test_this_change_does_not_grow_the_source_without_saying_why():
    shallow = G.run(ROOT, "rev-parse", "--is-shallow-repository")
    if not (ROOT / ".git").exists() or shallow.out.strip() == "true":
        pytest.skip("not measured: no history to compare with (an export or a shallow clone)")
    assert size.problems(ROOT) == []  # no base with full history is a failure, not a pass


def _git(repo: Path, *args: str) -> None:
    G.run(repo, "-c", "user.name=t", "-c", "user.email=t@t", *args, check=True)


def _write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, "ddflow/a.py", "x = 1\n" * 10)
    _write(tmp_path, "ddflow/sub/b.py", "y = 2\n" * 10)
    _write(tmp_path, f"{size.RAISES}/old.toml", 'bytes = 9999\nreason = "an earlier change"\n')
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "checkout", "-qb", "change")
    return tmp_path


def test_growth_is_refused_and_the_message_says_how_to_raise_it(repo):
    _write(repo, "ddflow/new.py", "z = 3\n" * 5)  # untracked counts too
    [message] = size.problems(repo, size.base_commit(repo))
    assert "grew by 30 bytes" in message and f"write {size.RAISES}/<item id>.toml" in message
    assert message.endswith('\nbytes = 30\nreason = "<why>"')


def test_moving_and_deleting_code_passes_and_other_files_do_not_count(repo):
    _write(repo, "ddflow/a.py", "x = 1\n" * 15)
    (repo / "ddflow/sub/b.py").unlink()
    _write(repo, "ddflow/notes.md", "n" * 500)
    _write(repo, "tests/test_big.py", "t = 1\n" * 500)
    assert size.problems(repo, size.base_commit(repo)) == []


def test_a_new_raise_file_pays_for_that_much_growth_and_an_old_one_for_none(repo):
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)  # +60
    base = size.base_commit(repo)
    assert size.problems(repo, base), "the raise already on the base licenses nothing"
    _write(repo, f"{size.RAISES}/item.toml", 'bytes = 59\nreason = "the new door needs it"\n')
    assert size.problems(repo, base)
    _write(repo, f"{size.RAISES}/item.toml", 'bytes = 60\nreason = "the new door needs it"\n')
    assert size.problems(repo, base) == []


@pytest.mark.parametrize(
    "text",
    [
        "bytes = 100\n",
        'bytes = 100\nreason = "because"\n',
        'bytes = "100"\nreason = "the new door needs it"\n',
        "bytes = = 1\n",
    ],
)
def test_a_raise_without_a_number_and_a_reason_is_refused(repo, text):
    _write(repo, f"{size.RAISES}/item.toml", text)
    [message] = size.problems(repo, size.base_commit(repo))
    assert f"{size.RAISES}/item.toml" in message


def test_the_base_is_the_fork_point_so_growth_on_main_since_does_not_count(repo):
    _git(repo, "checkout", "-q", "main")
    _write(repo, "ddflow/later.py", "w = 4\n" * 50)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main moved")
    _git(repo, "checkout", "-q", "change")
    _write(repo, "ddflow/a.py", "x = 1\n" * 11)
    assert size.problems(repo, size.base_commit(repo))


def test_what_cannot_be_measured_is_an_error_not_a_pass(repo):
    with pytest.raises(RuntimeError, match="cannot measure"):
        size.base_commit(repo, ("no-such-branch",))
    with pytest.raises(RuntimeError, match="cannot measure"):
        size.problems(repo, "no-such-ref")


def test_a_crlf_checkout_of_an_unchanged_tree_has_not_grown(repo):
    (repo / "ddflow/a.py").write_bytes(b"x = 1\r\n" * 10)
    assert size.problems(repo, size.base_commit(repo)) == []


def test_growth_on_a_base_that_stores_crlf_is_still_growth(repo):
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "ddflow/a.py").write_bytes(b"x = 1\r\n" * 10)
    _git(repo, "commit", "-qam", "stored with CRLF")
    (repo / "ddflow/a.py").write_bytes(b"x = 1\r\n" * 10 + b"z = 3\n")
    [message] = size.problems(repo, "HEAD")
    assert "grew by 6 bytes" in message


def test_a_local_main_left_behind_does_not_charge_the_change_for_others(repo):
    _git(repo, "checkout", "-qb", "remote", "main")
    _write(repo, "ddflow/theirs.py", "w = 4\n" * 50)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "landed by another")
    _git(repo, "checkout", "-qb", "mine")
    assert size.problems(repo, size.base_commit(repo, ("main", "remote"))) == []
    assert size.base_commit(repo, ("remote", "main")) == size.base_commit(repo, ("main", "remote"))


def _content(message: str) -> str:
    return "\n".join(message.splitlines()[-2:]) + "\n"


def test_the_refusal_names_the_items_raise_file_and_content_that_then_passes(repo):
    _git(repo, "checkout", "-qb", "ddflow/T1")
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)
    _git(repo, "commit", "-qam", "grow")
    base = size.base_commit(repo)
    [message] = size.problems(repo, base)
    assert f"write {size.RAISES}/T1.toml" in message
    _write(repo, f"{size.RAISES}/T1.toml", _content(message))
    assert size.problems(repo, base), "the placeholder is not a reason"
    _write(repo, f"{size.RAISES}/T1.toml", _content(message).replace("<why>", "the door needs it"))
    assert size.problems(repo, base) == []
    _write(repo, "ddflow/a.py", "x = 1\n" * 25)  # grown further: the same file, a new total
    [message] = size.problems(repo, base)
    assert f"{size.RAISES}/T1.toml" in message and "\nbytes = 90\n" in message


def test_a_detached_merge_still_names_the_item(repo):
    _git(repo, "checkout", "-qb", "ddflow/T2")
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)
    _git(repo, "commit", "-qam", "grow")
    _git(repo, "checkout", "-q", "main")
    _write(repo, "other.txt", "moved\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main moved")
    _git(repo, "checkout", "-q", "--detach")
    _git(repo, "merge", "-q", "--no-ff", "-m", "scratch", "ddflow/T2")
    [message] = size.problems(repo, size.base_commit(repo))
    assert f"{size.RAISES}/T2.toml" in message


def test_an_invalid_raise_file_is_not_counted_into_the_number_to_write(repo):
    _git(repo, "checkout", "-qb", "ddflow/T3")
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)  # +60, on a branch with no commit yet
    _write(repo, f"{size.RAISES}/T3.toml", 'bytes = 40\nreason = "because"\n')
    messages = size.problems(repo, size.base_commit(repo))
    assert f"write {size.RAISES}/T3.toml" in messages[-1]
    assert "\nbytes = 60\n" in messages[-1]


def test_a_detached_plain_commit_does_not_borrow_its_parents_item(repo):
    _git(repo, "checkout", "-qb", "ddflow/OLD")
    _write(repo, "ddflow/a.py", "x = 1\n" * 11)
    _git(repo, "commit", "-qam", "old")
    _git(repo, "checkout", "-q", "--detach")
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)
    _git(repo, "commit", "-qam", "nobody's")
    [message] = size.problems(repo, size.base_commit(repo))
    assert f"{size.RAISES}/<item id>.toml" in message


def test_a_branch_of_another_kind_does_not_borrow_an_items_name(repo):
    _git(repo, "checkout", "-qb", "ddflow/T4")
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)
    _git(repo, "commit", "-qam", "grow")
    _git(repo, "checkout", "-qb", "topic")
    [message] = size.problems(repo, size.base_commit(repo))
    assert f"{size.RAISES}/<item id>.toml" in message


def _raise(repo: Path, name: str, number: int) -> None:
    _write(repo, f"{size.RAISES}/{name}.toml", f'bytes = {number}\nreason = "the door needs it"\n')


def test_a_raise_far_above_the_growth_is_refused_with_the_right_content(repo):
    """B-size-raise-accepts-any-number: `bytes = 16817234`, the total of the source, for a growth of
    6533 passed, and the change could then have grown by 16 MB unseen."""
    _git(repo, "checkout", "-qb", "ddflow/T1")
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)  # +60
    _raise(repo, "T1", 16817234)
    base = size.base_commit(repo)
    [message] = size.problems(repo, base)
    assert "allow 16817234 bytes" in message and "adds 60" in message
    assert f"write {size.RAISES}/T1.toml" in message
    _write(repo, f"{size.RAISES}/T1.toml", _content(message).replace("<why>", "the door needs it"))
    assert size.problems(repo, base) == []


@pytest.mark.parametrize("over, fine", [(0, True), (size.MARGIN, True), (size.MARGIN + 1, False)])
def test_a_little_more_than_the_growth_is_accepted(repo, over, fine):
    """A line taken out after the number was written is no reason to write it again."""
    _write(repo, "ddflow/a.py", "x = 1\n" * 20)
    _raise(repo, "item", 60 + over)
    assert (size.problems(repo, size.base_commit(repo)) == []) is fine


@pytest.mark.parametrize("number", [500, 1])
def test_a_change_that_shrinks_the_code_needs_no_raise(repo, number):
    (repo / "ddflow/a.py").write_text("x = 1\n" * 1000)
    _git(repo, "commit", "-qam", "large")
    _git(repo, "branch", "-f", "main")
    _write(repo, "ddflow/a.py", "x = 1\n")
    assert size.problems(repo, size.base_commit(repo)) == []
    _raise(repo, "item", number)
    [message] = size.problems(repo, size.base_commit(repo))
    assert f"delete {size.RAISES}/item.toml" in message and "bytes =" not in message


def test_several_raises_of_one_change_are_judged_by_their_sum(repo):
    _git(repo, "checkout", "-qb", "ddflow/T1")
    _write(repo, "ddflow/a.py", "x = 1\n" * 210)  # +1200
    _raise(repo, "T1-2", 400)
    _raise(repo, "T1", 800)
    base = size.base_commit(repo)
    assert size.problems(repo, base) == []
    _raise(repo, "T1", 5000)
    [message] = size.problems(repo, base)
    assert "\nbytes = 1200\n" in message and f"write {size.RAISES}/T1.toml" in message
    assert f"delete {size.RAISES}/T1-2.toml" in message, "all that is to be done is said at once"
    (repo / size.RAISES / "T1-2.toml").unlink()
    _raise(repo, "T1", 1200)
    assert size.problems(repo, base) == []


def test_all_raises_are_named_when_the_change_does_not_grow(repo):
    _raise(repo, "one", 600)
    _raise(repo, "two", 400)
    [message] = size.problems(repo, size.base_commit(repo))
    assert f"delete {size.RAISES}/one.toml, {size.RAISES}/two.toml" in message


def test_a_raise_that_is_on_main_is_not_judged(repo):
    """Three of them are more than 1000 bytes above the growth of their landing."""
    assert size.problems(repo, size.base_commit(repo)) == []


def _landed(repo: Path, item: str, rel: str, text: str, number: int = 0) -> None:
    _git(repo, "checkout", "-q", "-b", f"ddflow/{item}", "main")
    _write(repo, rel, text)
    if number:
        _raise(repo, item, number)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", item)
    _git(repo, "checkout", "-q", "batch")
    _git(repo, "merge", "-q", "--no-ff", "-m", item, f"ddflow/{item}")


def test_a_batch_is_not_refused_for_what_one_item_deletes(repo):
    """The merge queue checks several items in one tree, and two can change one file. Each was judged on
    its own before it got there; that the code grows more than the raises allow is refused as before."""
    _write(repo, "ddflow/big.py", "x = 1\n" * 1000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "big")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "change")
    _git(repo, "checkout", "-q", "-b", "batch")
    _landed(repo, "SMALLER", "ddflow/big.py", "x = 1\n" * 800)
    _landed(repo, "LARGER", "ddflow/new.py", "z = 3\n" * 200, 1200)
    base = size.base_commit(repo)
    assert size.problems(repo, base) == []
    _write(repo, "ddflow/more.py", "z = 3\n" * 500)
    [message] = size.problems(repo, base)
    assert "grew by 3000 bytes" in message


def test_an_item_that_merged_main_is_judged_by_its_own_growth(repo):
    """A merge of main into the item, and the scratch merge of a ci run, make no batch of it."""
    _git(repo, "checkout", "-q", "-b", "ddflow/T1")
    _write(repo, "ddflow/a.py", "x = 1\n")
    _write(repo, "ddflow/new.py", "z = 3\n" * 200)
    _raise(repo, "T1", 1200)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "moved")
    for n in range(2):
        _git(repo, "checkout", "-q", "main")
        _write(repo, f"other{n}.txt", "moved\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "main moved")
        _git(repo, "checkout", "-q", "ddflow/T1")
        _git(repo, "merge", "-q", "--no-ff", "-m", "sync", "main")
    _raise(repo, "T1", 1200 + size.MARGIN)  # 54 bytes were taken out
    [message] = size.problems(repo, size.base_commit(repo))
    assert "\nbytes = 1146\n" in message
