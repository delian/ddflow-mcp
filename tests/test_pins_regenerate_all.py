"""`ddflow pins regenerate --all`: ONE approval request names every stale pin (AA-pins-regenerate-all).

The recipes below are three small pins: `late` needs `early` (so `early` is re-recorded first
whatever order the file lists them), and `calm` is current and must stay out of the request."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services import pins as PN
from ddflow.services.ask import engine as E
from tests.test_pins_regenerate import ddflow_cli, git

GEN = """\
import sys
from pathlib import Path

name, version = sys.argv[1], Path("version.txt").read_text()
pin = Path(name + ".txt")
if "--check" in sys.argv:
    sys.exit(0 if pin.exists() and pin.read_text() == version else 1)
pin.write_text(version)
with Path("order.log").open("a") as fh:
    fh.write(name + "\\n")
"""

RECIPES = """\
[[pin]]
name = "late"
files = ["late.txt"]
needs = ["early"]
check = ["{python}", "gen.py", "late", "--check"]
regen = ["{python}", "gen.py", "late"]

[[pin]]
name = "early"
files = ["early.txt"]
check = ["{python}", "gen.py", "early", "--check"]
regen = ["{python}", "gen.py", "early"]

[[pin]]
name = "calm"
files = ["calm.txt"]
check = ["{python}", "-c", "import sys; sys.exit(0)"]
regen = ["{python}", "-c", "open('calm.txt','w').write('x')"]
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        git(r, "config", k, v)
    (r / "gen.py").write_text(GEN)
    (r / "version.txt").write_text("1\n")
    (r / "early.txt").write_text("1\n")
    (r / "late.txt").write_text("1\n")
    (r / "calm.txt").write_text("x")
    (r / ".ddflow").mkdir()
    (r / ".ddflow" / "pins.toml").write_text(RECIPES)
    (r / ".gitignore").write_text("__pycache__/\n.ddflow/local/\norder.log\n")
    (r / ".gitattributes").write_text(".ddflow/events/*.jsonl merge=union\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    return r


def open_requests(repo: Path) -> list[dict]:
    log = EventLog(repo, "t")
    rows = E.pending(fold(log.read_all(), strict=False))
    return [r for r in rows if r["verb"] == "pins.regenerate"]


def approve_open(repo: Path) -> str:
    """Answer the one open `pins.regenerate` request as a person; its id."""
    (row,) = open_requests(repo)
    cfg = Config.load(repo)
    log = EventLog(repo, "t")
    E.answer(
        log, cfg, row["id"], "approved", actor=A.resolve_actor(cfg, "me"), digest=row["digest"]
    )
    return row["id"]


def stale_two(repo: Path) -> None:
    (repo / "version.txt").write_text("2\n")  # early and late are now stale; calm is current


def test_all_files_one_request_naming_every_stale_pin_and_not_the_current_one(repo: Path):
    stale_two(repo)
    done = ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", "request")
    assert done.returncode == 3, done.stdout + done.stderr
    text = done.stdout + done.stderr
    assert "requested" in text
    (row,) = open_requests(repo)  # ONE request for the set
    shown = " ".join(str(v) for v in row.values())
    assert "early" in shown and "late" in shown and "calm" not in shown
    assert (repo / "late.txt").read_text() == "1\n"  # nothing was re-recorded


def test_the_request_names_each_stale_pin_with_its_recorded_before_digest(repo: Path):
    stale_two(repo)
    ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", "request")
    (row,) = open_requests(repo)
    cfg = Config.load(repo)
    from ddflow.services import pins_written as PW
    from ddflow.services.approvals import class_states as APCS

    for name in ("early", "late"):
        digest = APCS.pins_state(PW.snapshot(repo, [f"{name}.txt"]))[:12]
        assert f"{name}:{digest}" in str(row), (name, row)
    assert cfg  # the config loads: the request is of this project's recipes


def test_one_approval_regenerates_all_in_dependency_order_and_is_spent_once(repo: Path):
    stale_two(repo)
    ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", "request")
    ask = approve_open(repo)
    done = ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", ask)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (repo / "early.txt").read_text() == "2\n"
    assert (repo / "late.txt").read_text() == "2\n"
    assert (repo / "order.log").read_text().split() == ["early", "late"]  # needs first
    # the per-pin diff summary: what changed in each file
    assert "early: re-recorded" in done.stdout and "+1/-1" in done.stdout
    # the single use is spent: it cannot re-record a second time
    (repo / "version.txt").write_text("3\n")
    again = ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", ask)
    assert again.returncode == 3, again.stdout + again.stderr
    assert (repo / "early.txt").read_text() == "2\n"


def test_the_approval_is_refused_when_the_stale_set_changed_after_the_request(repo: Path):
    stale_two(repo)
    ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", "request")
    ask = approve_open(repo)
    (repo / "calm.txt").write_text("changed")  # another pin file moved: the set recorded differs
    (repo / "version.txt").write_text("3\n")  # and the stale pins' own bytes are what they were
    done = ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", ask)
    assert done.returncode == 3, done.stdout + done.stderr
    assert (repo / "early.txt").read_text() == "1\n"


def test_all_with_nothing_stale_files_no_request(repo: Path):
    done = ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", "request")
    assert done.returncode == 2, done.stdout + done.stderr
    assert "nothing" in (done.stdout + done.stderr).lower() or "no pin is stale" in done.stdout
    assert open_requests(repo) == []


def test_all_and_only_are_exclusive(repo: Path):
    done = ddflow_cli(repo, "pins", "regenerate", "--all", "--only", "early")
    assert done.returncode != 0
    assert "--all" in done.stdout + done.stderr and "--only" in done.stdout + done.stderr


def test_the_per_pin_form_still_files_its_own_request(repo: Path):
    stale_two(repo)
    done = ddflow_cli(repo, "pins", "regenerate", "--only", "early", "--approval", "request")
    assert done.returncode == 3, done.stdout + done.stderr
    (row,) = open_requests(repo)
    assert "late:" not in str(row)


def test_recipe_needs_orders_the_loaded_recipes_and_a_cycle_or_unknown_need_is_refused(
    tmp_path: Path,
):
    one = {"name": "a", "check": ["x"], "regen": ["x"]}
    del one  # the loader is exercised through files below
    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)

    def load(body: str):
        (tmp_path / cfg.pins.recipes_file).write_text(body)
        return PN.load_recipes(tmp_path, cfg)

    pin = '[[pin]]\nname = "{n}"\nneeds = {needs}\ncheck = ["x"]\nregen = ["x"]\n'
    ok = load(pin.format(n="b", needs='["a"]') + pin.format(n="a", needs="[]"))
    assert [r.name for r in PN.in_order(ok)] == ["a", "b"]
    with pytest.raises(ValueError, match="needs"):
        load(pin.format(n="a", needs='["nosuch"]'))
    with pytest.raises(ValueError, match="cycle"):
        load(pin.format(n="a", needs='["b"]') + pin.format(n="b", needs='["a"]'))


def test_a_pin_output_that_did_not_exist_is_counted_as_new_in_the_diff_summary(repo: Path):
    git(repo, "rm", "-q", "--cached", "early.txt")
    git(repo, "commit", "-qm", "untrack")
    (repo / "early.txt").unlink()
    ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", "request")
    ask = approve_open(repo)
    done = ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", ask)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "early: re-recorded" in done.stdout and "1 new" in done.stdout


def test_only_with_a_list_files_one_request_for_just_those_stale_pins(repo: Path):
    stale_two(repo)
    done = ddflow_cli(repo, "pins", "regenerate", "--only", "early,calm", "--approval", "request")
    assert done.returncode == 3, done.stdout + done.stderr
    (row,) = open_requests(repo)
    assert "early:" in str(row) and "late:" not in str(row)
    ask = approve_open(repo)
    ok = ddflow_cli(repo, "pins", "regenerate", "--only", "early,calm", "--approval", ask)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert (repo / "early.txt").read_text() == "2\n"
    assert (repo / "late.txt").read_text() == "1\n"  # not in the list: untouched


def test_only_list_with_an_unknown_name_is_refused_before_a_request(repo: Path):
    done = ddflow_cli(repo, "pins", "regenerate", "--only", "early,nosuch", "--approval", "request")
    assert done.returncode != 0 and "nosuch" in done.stdout + done.stderr
    assert open_requests(repo) == []


def test_only_list_as_a_person_re_records_just_those_pins_and_check_looks_only_at_them(repo: Path):
    stale_two(repo)
    checked = ddflow_cli(repo, "pins", "regenerate", "--only", "early,calm", "--check", person=True)
    assert "late" not in checked.stdout + checked.stderr and "early" in checked.stdout
    done = ddflow_cli(repo, "pins", "regenerate", "--only", "early,calm", person=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (repo / "early.txt").read_text() == "2\n"
    assert (repo / "late.txt").read_text() == "1\n"  # out of the list: not re-recorded
    bad = ddflow_cli(repo, "pins", "regenerate", "--only", "early,nosuch", person=True)
    assert bad.returncode != 0 and "nosuch" in bad.stdout + bad.stderr


def test_an_empty_only_list_names_no_pin_and_files_nothing(repo: Path):
    stale_two(repo)
    done = ddflow_cli(repo, "pins", "regenerate", "--only", ",", "--approval", "request")
    assert done.returncode != 0 and "empty" in done.stdout + done.stderr
    assert open_requests(repo) == []


def test_all_with_recipes_that_do_not_parse_fails_without_a_request(repo: Path):
    (repo / ".ddflow" / "pins.toml").write_text("[[pin]]\nname = \n")
    done = ddflow_cli(repo, "pins", "regenerate", "--all", "--approval", "request")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "Traceback" not in done.stdout + done.stderr
    assert open_requests(repo) == []
