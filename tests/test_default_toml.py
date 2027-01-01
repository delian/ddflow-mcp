"""The packaged `default.d/`, one file per section and gate: generated, pinned, and the lowest config layer (CE-defaults-file).

`Config()` and `DEFAULT_GATES` are still the source of the values (CE-defaults-source moves
them): this file proves the generated copy says exactly what they say, that `Config.load`
reads it first, and that a damaged copy can not stop a command, the one that repairs it included.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from _cli_helpers import run_cli
from _wait import slow_factor

from ddflow.api import setup as API
from ddflow.config import Config, _packaged
from ddflow.config_sections._layers import PACKAGED_DIR, read_dropin_dir
from ddflow.services.gates.defs import DEFAULT_GATES, GateDef
from ddflow.views import default_toml as DT

#: Best of five, in milliseconds, for one process's read, parse and comparison. Measured at
#: about 5 ms on the reference host (R555dc3c874); the ceiling leaves room for a shared host.
LOAD_BUDGET_MS = 25.0


def _project(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".ddflow").mkdir(parents=True)
    (repo / ".ddflow" / "config.toml").write_text("[lease]\nttl_s = 1800\n", "utf-8")
    return repo


def _shipped() -> dict:
    return read_dropin_dir(PACKAGED_DIR)


@pytest.fixture
def packaged(monkeypatch):
    """Point the layer at a file of the test's own, and forget it afterwards."""

    def use(path: Path) -> None:
        monkeypatch.setattr(_packaged, "PACKAGED_DEFAULTS", path)
        monkeypatch.setattr(_packaged, "PACKAGED_DIR", path.parent / "no-default.d")
        _packaged.packaged.cache_clear()
        _packaged._SAID.clear()

    yield use
    _packaged.packaged.cache_clear()
    _packaged._SAID.clear()


# -- the generated file ---------------------------------------------------------------
def test_the_shipped_file_is_what_the_declarations_render():
    """Fails when a knob or a default gate changed: `ddflow pins regenerate --only default-toml`."""
    assert DT.stale() == []


def test_the_files_joined_say_exactly_what_one_file_would():
    """The split hides no growth: without each file's own first line the whole is the printed catalogue,
    which grows by a new setting's line and by nothing else."""
    printed = tomllib.loads(DT.render())
    assert _shipped() == printed and DT.current() == DT.render()
    bodies = [text.partition("\n")[2] for text in DT.on_disk().values()]
    assert sum(map(len, bodies)) + len(bodies) - 1 + len(DT.HEADER) + 1 == len(DT.render())


def test_each_section_and_each_gate_has_its_own_file():
    names = {f"{sec}.toml" for sec in Config()._sections()} | {
        f"gate-{g}.toml" for g in DEFAULT_GATES
    }
    assert {p.name for p in PACKAGED_DIR.iterdir()} == names
    assert not (PACKAGED_DIR.parent / "default.toml").exists()


def test_every_knob_is_in_the_file_with_its_exact_default():
    cfg, data = Config(), _shipped()
    for sec in cfg._sections():
        want = dataclasses.asdict(getattr(cfg, sec))
        assert data[sec] == want, sec


def test_the_file_names_no_section_or_knob_the_code_lacks():
    cfg = Config()
    assert set(_shipped()) == {*cfg._sections(), "gate"}


def test_the_default_gates_rebuild_from_their_tables():
    """`required` is left out: `[gates].required` decides it (B4d206ede45), and `load_gates`
    would otherwise read a table that restates it as a project override."""
    gates = _shipped()["gate"]
    assert set(gates) == set(DEFAULT_GATES)
    for gid, gate in DEFAULT_GATES.items():
        assert "required" not in gates[gid] and "id" not in gates[gid]
        built = GateDef(id=gid, required=gate.required, **gates[gid])
        assert built == gate, gid


def test_required_gates_stay_stated_once_in_the_gates_section():
    data = _shipped()
    assert data["gates"]["required"] == Config().gates.required
    assert data["gates"]["task_pipeline"] == Config().gates.task_pipeline
    assert data["flow"]["model"] == Config().flow.model


def test_the_standards_prompt_names_the_branch_review_base():
    """`roborev review --branch` in a linked worktree auto-detects the base as origin/main
    (8640 stale commits) and its job sha is then refused by `--reviewed-sha`; the prompt
    must name `--base main` so the review runs against the right base (B703e9187e2)."""
    assert "--base main" in DEFAULT_GATES["standards"].prompt


def test_the_file_stays_under_the_size_limit():
    limit = Config().quality.default_toml_max_bytes
    over = [name for name, text in DT.on_disk().items() if len(text.encode()) >= limit]
    assert over == []


def test_the_size_limit_assert_renders_no_config_repr():
    """B82787201d0: ci's "new offender in an already-red test" compares the assertion text, so
    a failure reason that embeds `Config()`'s dataclass repr reads as a NEW failure whenever a
    knob is added. The size-limit assert must not reference `Config` -- neither its expression
    nor its message."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(test_the_file_stays_under_the_size_limit))
    (fn,) = tree.body
    (assert_node,) = (n for n in ast.walk(fn) if isinstance(n, ast.Assert))
    names_config = any(isinstance(n, ast.Name) and n.id == "Config" for n in ast.walk(assert_node))
    assert not names_config


def test_the_default_toml_size_bound_has_no_zero_off_meaning():
    """B9c002fb8a5: `max_file_bytes` lets 0 turn its check off, but `default_toml_max_bytes`
    bounds a generated file that is never empty, so a 0 here (accepted while the check was
    `int_at_least(0)`) makes `test_the_file_stays_under_the_size_limit` fail unconditionally.
    The check must reject 0 instead of silently accepting a bound no file can meet."""
    import ddflow.config as C

    assert C._KNOB_CHECKS["quality.default_toml_max_bytes"](0) == "must be an integer >= 1"


@pytest.fixture
def generated(tmp_path, monkeypatch):
    """A folder of the test's own that holds what the generator wrote."""
    folder = tmp_path / "default.d"
    monkeypatch.setattr(DT, "PACKAGED_DIR", folder)
    assert DT.main([]) == 0
    return folder


@pytest.mark.parametrize("damage", [b"\xff\xfe not utf-8", b"", b"[lease]\nttl_s = 1\n", None])
def test_a_damaged_stale_or_missing_file_is_named_by_the_check_and_repaired(
    generated, capsys, damage
):
    """The repair must survive what it repairs."""
    path = generated / "lease.toml"
    path.unlink() if damage is None else path.write_bytes(damage)
    assert DT.main(["--check"]) == 1 and "lease.toml" in capsys.readouterr().out
    assert DT.main([]) == 0
    assert DT.stale() == [] and DT.main(["--check"]) == 0


def test_a_file_no_section_owns_is_stale_and_goes(generated, capsys):
    """A removed section leaves its file behind on a branch: the loader would read it."""
    (generated / "no-such-section.toml").write_text("[no-such-section]\nx = 1\n", "utf-8")
    assert DT.main(["--check"]) == 1 and "no-such-section.toml" in capsys.readouterr().out
    assert DT.main([]) == 0
    assert not (generated / "no-such-section.toml").exists()


def test_a_leftover_of_another_kind_is_stale_and_goes(generated, capsys):
    (generated / "lease.toml.orig").write_text("old\n", "utf-8")
    assert DT.main(["--check"]) == 1 and "lease.toml.orig" in capsys.readouterr().out
    assert DT.main([]) == 0 and DT.stale() == []


def test_one_unreadable_file_hides_no_other(generated, monkeypatch):
    extra = generated / "no-such-section.toml"
    extra.write_text("[no-such-section]\n", "utf-8")
    real = Path.read_bytes

    def read(self):
        if self == extra:
            raise PermissionError(13, "denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read)
    assert DT.stale() == ["no-such-section.toml"]
    assert DT.write() is True and not extra.exists() and DT.stale() == []


def test_a_write_touches_only_the_files_that_changed(generated):
    before = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in generated.iterdir()}
    lease = generated / "lease.toml"
    lease.write_text("stale\n", "utf-8")
    DT.write()
    after = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in generated.iterdir()}
    assert {n for n in after if after[n] != before[n]} == {"lease.toml"} and set(after) == set(
        before
    )


# -- the lowest layer -----------------------------------------------------------------
def test_a_value_only_the_packaged_file_holds_is_loaded_and_still_called_default(
    packaged, tmp_path
):
    path = tmp_path / "default.toml"
    path.write_text("[lease]\nttl_s = 4242\n", "utf-8")
    packaged(path)
    cfg = Config.load(None, env={})
    assert cfg.lease.ttl_s == 4242
    assert cfg.sources["lease.ttl_s"] == "default"


def test_project_local_and_env_layers_all_beat_the_packaged_file(packaged, tmp_path):
    path = tmp_path / "default.toml"
    path.write_text("[lease]\nttl_s = 4242\nheartbeat_s = 42\n", "utf-8")
    packaged(path)
    repo = tmp_path / "repo"
    (repo / ".ddflow" / "local").mkdir(parents=True)
    (repo / ".ddflow" / "config.toml").write_text("[lease]\nttl_s = 7000\n", "utf-8")
    cfg = Config.load(repo, env={})
    assert (cfg.lease.ttl_s, cfg.sources["lease.ttl_s"]) == (7000, "file")
    assert cfg.lease.heartbeat_s == 42
    (repo / ".ddflow" / "local" / "config.toml").write_text("[lease]\nttl_s = 7100\n", "utf-8")
    assert Config.load(repo, env={}).lease.ttl_s == 7100
    env = {"DDFLOW_LEASE_TTL_S": "7200"}
    assert Config.load(repo, env=env).lease.ttl_s == 7200


def test_two_loads_never_share_a_packaged_list(packaged, tmp_path):
    path = tmp_path / "default.toml"
    path.write_text('[gates]\nrequired = ["merge"]\n', "utf-8")
    packaged(path)
    Config.load(None, env={}).gates.required.append("oops")
    assert Config.load(None, env={}).gates.required == ["merge"]


def test_the_file_is_read_once_per_process(packaged, tmp_path, monkeypatch):
    path = tmp_path / "default.toml"
    path.write_text("[lease]\nttl_s = 4242\n", "utf-8")
    packaged(path)
    reads = []
    real = _packaged.read_toml
    monkeypatch.setattr(_packaged, "read_toml", lambda p: reads.append(p) or real(p))
    for _ in range(3):
        assert Config.load(None, env={}).lease.ttl_s == 4242
    assert reads == [path]


@pytest.mark.parametrize(
    "text",
    [
        "<<<<<<< ours\n[lease]\nttl_s = 1\n=======\nttl_s = 2\n>>>>>>> theirs\n",
        "[lease\nttl_s = ",
    ],
    ids=["merge-conflict", "malformed"],
)
def test_a_damaged_file_warns_and_leaves_the_built_in_defaults(packaged, tmp_path, capsys, text):
    """`ddflow pins regenerate` is the repair and it loads config: it must still run."""
    path = tmp_path / "default.toml"
    path.write_text(text, "utf-8")
    packaged(path)
    assert Config.load(None, env={}).lease.ttl_s == Config().lease.ttl_s
    Config.load(None, env={})
    err = capsys.readouterr().err
    assert err.count("ddflow: warning") == 1 and "pins regenerate" in err


def test_a_missing_file_warns_and_leaves_the_built_in_defaults(packaged, tmp_path, capsys):
    packaged(tmp_path / "absent.toml")
    assert Config.load(None, env={}).lease.ttl_s == Config().lease.ttl_s
    assert "absent.toml" in capsys.readouterr().err


def test_a_key_the_code_lost_is_drift_and_never_an_unknown_knob(packaged, tmp_path, capsys):
    """A branch removed a knob and has not regenerated: said like any other drift, and not as
    a project's unknown key, which `doctor` would blame on the project's own config."""
    path = tmp_path / "default.toml"
    path.write_text("[lease]\nno_such_knob = 1\n[no_such_section]\nx = 1\n", "utf-8")
    packaged(path)
    assert not Config.load(None, env={}).unknown_knobs
    err = capsys.readouterr().err
    assert "lease.no_such_knob" in err and "[no_such_section]" in err
    assert "pins regenerate" in err


def test_a_known_section_that_is_not_a_table_warns(packaged, tmp_path, capsys):
    path = tmp_path / "default.toml"
    path.write_text('review = "not-a-table"\n', "utf-8")
    packaged(path)
    assert Config.load(None, env={}).review == Config().review
    err = capsys.readouterr().err
    assert "[review]" in err and "pins regenerate" in err


def test_the_shipped_file_loads_without_a_word(capsys):
    """`[gate.*]` is no section of `Config`, and that is not drift."""
    _packaged.packaged.cache_clear()
    _packaged._SAID.clear()
    Config.load(None, env={})
    assert capsys.readouterr().err == ""


def test_importing_config_does_not_import_the_generator():
    """The deterministic half of the budget (r-perf-budget): the hook path pays for the file,
    never for the renderer or the gate definitions behind it."""
    code = (
        "import sys, ddflow.config; ddflow.config.Config.load(None, env={}); "
        "print([m for m in ('ddflow.views.default_toml', 'ddflow.services.gates.defs') "
        "if m in sys.modules])"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    )
    assert done.stdout.strip() == "[]"


def test_a_dunder_key_is_not_taken_for_a_knob(packaged, tmp_path, capsys):
    """Every object has `__class__`: only a declared field is a knob."""
    path = tmp_path / "default.toml"
    path.write_text('[lease]\n__class__ = "broken"\n__module__ = "broken"\n', "utf-8")
    packaged(path)
    assert Config.load(None, env={}).lease.ttl_s == Config().lease.ttl_s
    assert "lease.__class__" in capsys.readouterr().err


def test_a_stale_value_applies_but_never_silently(packaged, tmp_path, capsys):
    """The layer wins over the dataclass, as it must once CE-defaults-source moves the values;
    until then any difference is drift, so it is said, once, with the repair."""
    path = tmp_path / "default.toml"
    path.write_text("[lease]\nttl_s = 4242\nheartbeat_s = 42\n", "utf-8")
    packaged(path)
    assert Config.load(None, env={}).lease.ttl_s == 4242
    Config.load(None, env={})
    err = capsys.readouterr().err
    assert err.count("ddflow: warning") == 1
    assert "lease.ttl_s" in err and "lease.heartbeat_s" in err and "pins regenerate" in err
    assert "built-in defaults apply" not in err


def test_the_stale_warning_names_a_bounded_number_of_keys(packaged, tmp_path, capsys):
    knobs = [f.name for f in dataclasses.fields(Config().lease) if f.type == "int"]
    path = tmp_path / "default.toml"
    path.write_text("[lease]\n" + "".join(f"{k} = 987654\n" for k in knobs), "utf-8")
    packaged(path)
    Config.load(None, env={})
    err = capsys.readouterr().err
    assert len(knobs) > _packaged.DRIFT_SHOWN
    assert err.count("lease.") == _packaged.DRIFT_SHOWN
    assert f"and {len(knobs) - _packaged.DRIFT_SHOWN} more" in err


def test_a_bad_value_warns_and_keeps_the_built_in_default(packaged, tmp_path, capsys):
    path = tmp_path / "default.toml"
    path.write_text('[flow]\nmodel = "no-such-model"\n[lease]\nttl_s = 4242\n', "utf-8")
    packaged(path)
    cfg = Config.load(None, env={})
    assert cfg.flow.model == Config().flow.model and cfg.lease.ttl_s == 4242
    assert "flow.model" in capsys.readouterr().err


def test_load_adds_no_work_when_the_file_matches(monkeypatch):
    """The pinned state: nothing differs, so no knob is coerced or re-sourced."""
    calls = []
    real = Config._apply_knob
    monkeypatch.setattr(Config, "_apply_knob", lambda self, *a: calls.append(a) or real(self, *a))
    Config.load(None, env={})
    assert calls == []


def test_the_load_cost_stays_inside_its_budget():
    """CONFORMANCE: the hook path must not get slower than this. Best of five and scaled by
    `slow_factor`, so a busy host reads as the cost and not as the load on it; the counters
    above are what gate hard (r-perf-budget). In a process of its own, as a command is: here an
    audit hook of `conftest.py` resolves every path that is opened, which no command does."""
    code = (
        "import time; from ddflow.config import Config, _packaged as P; took = []\n"
        "for _ in range(5):\n"
        "    P.packaged.cache_clear(); start = time.perf_counter()\n"
        "    P.apply_packaged(Config()); took.append(time.perf_counter() - start)\n"
        "print(min(took) * 1000)"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    )
    assert float(done.stdout) < LOAD_BUDGET_MS * slow_factor()


# -- the surfaces ---------------------------------------------------------------------
def test_configure_prints_the_packaged_file(tmp_path):
    out = API.configure(tmp_path, API.ConfigEdit(defaults=True))
    assert out.exit == 0
    assert out.data["text"] == DT.render()


def _mcp_configure(repo: Path, **arguments) -> dict:
    from ddflow.surfaces.mcp import Server

    r = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_configure", "arguments": arguments},
        }
    )["result"]
    assert not r.get("isError"), r
    return r


def test_configure_defaults_over_mcp_returns_the_cut_packaged_file(tmp_path):
    """The packaged file (over the 20 KB result ceiling) is cut on a line boundary and its
    end names the call that prints it whole; the CLI's read stays whole."""
    whole = DT.render()
    text = _mcp_configure(_project(tmp_path), defaults=True)["content"][0]["text"]
    assert text != whole  # the file is over the ceiling: the answer must be cut
    assert len(text) <= 20_000, len(
        text
    )  # "cut to this many bytes": the ceiling is inclusive (B851cb0b3ad)
    shown = text.split("[...]")[0].rstrip("\n")
    assert shown and whole.startswith(shown)  # the file's own head, not a tail
    assert whole[len(shown)] == "\n"  # cut on a line boundary: the kept head ends at a line end
    assert len(shown) > 15_000  # near the budget, not a tiny slice
    not_shown = text.split("[...] ", 1)[1].split(" more line(s) not shown", 1)[0]
    assert not_shown.isdigit()
    assert int(not_shown) == len(whole.splitlines()) - len(shown.splitlines())
    assert "ddflow config defaults" in text


def test_configure_defaults_with_set_is_refused_not_dropped(tmp_path):
    """`defaults` prints the file instead of the knobs: a `set` beside it is refused (as the
    CLI refuses the flags `defaults` cannot honour), never silently dropped."""
    r = _mcp_configure(_project(tmp_path), defaults=True, set="lease.ttl_s", value="9")
    assert r["_meta"]["exit"] == 3
    assert "defaults" in r["content"][0]["text"] and "set" in r["content"][0]["text"]


@pytest.mark.parametrize("given", [{"filter": "lease"}, {"local": True}])
def test_mcp_defaults_refuses_what_it_would_drop(tmp_path, given):
    """Bug B0bb4616857: `filter` and `local` were dropped without a word; the CLI refuses both."""
    r = _mcp_configure(_project(tmp_path), defaults=True, **given)
    text = r["content"][0]["text"]
    assert r["_meta"]["exit"] == 3, text[:200]
    assert f"`{next(iter(given))}`" in text and "without" in text, text[:300]


def test_write_is_refused_outside_the_tree_the_code_came_from(tmp_path):
    """Run from a worktree the `ddflow` on PATH is the primary's code: a write there would
    land in another agent's tree."""
    before = DT.on_disk()
    out = API.configure(tmp_path, API.ConfigEdit(defaults=True, write=True))
    assert out.exit == 3
    assert "ddflow.views.default_toml" in out.reason
    assert DT.on_disk() == before


def test_write_is_refused_for_an_install_inside_the_repository(tmp_path, monkeypatch):
    """A `.venv` under the repository passes a path test and is still not the source."""
    folder = tmp_path / ".venv/lib/python3/site-packages/ddflow/templates/default.d"
    folder.mkdir(parents=True)
    target = folder / "lease.toml"
    target.write_text("installed\n", "utf-8")
    monkeypatch.setattr(DT, "PACKAGED_DIR", folder)
    out = API.configure(tmp_path, API.ConfigEdit(defaults=True, write=True))
    assert out.exit == 3
    assert target.read_text("utf-8") == "installed\n"


@pytest.mark.parametrize(
    "argv",
    [
        ("config", "defaults", "--append-toml", "[lease]\nttl_s = 9\n"),
        ("config", "defaults", "--local"),
        ("config", "defaults", "--filter", "lease"),
        ("config", "defaults", "--explain"),
    ],
    ids=["append", "local", "filter", "explain"],
)
def test_a_flag_defaults_can_not_honour_is_refused_not_dropped(tmp_path, argv):
    code, out, err = run_cli(_project(tmp_path), *argv)
    assert code == 1 and out == ""
    assert "--write" in err and argv[2] in err


@pytest.mark.parametrize(
    ("argv", "says", "never"),
    [
        (("config", "--write"), "goes with `defaults`", "takes no --set"),
        (("config", "--set", "lease.ttl_s", "9", "--write"), "takes no --set", "goes with"),
    ],
    ids=["bare", "with-set"],
)
def test_write_without_defaults_changes_nothing(tmp_path, argv, says, never):
    """Each misuse says its own thing: the other row's wording must not appear."""
    repo = _project(tmp_path)
    before = (repo / ".ddflow" / "config.toml").read_bytes()
    code, _out, err = run_cli(repo, *argv)
    assert code == 1 and says in err and never not in err
    assert "ddflow config defaults" in err
    assert (repo / ".ddflow" / "config.toml").read_bytes() == before


def test_set_beside_write_is_named_as_the_problem(tmp_path):
    """The message blames `--set`, not a missing `defaults`, and nothing is written."""
    before = DT.on_disk()
    code, out, err = run_cli(_project(tmp_path), "config", "--set", "lease.ttl_s", "9", "--write")
    assert code == 1 and out == ""
    assert "--set" in err and "goes with `defaults`" not in err
    assert DT.on_disk() == before


def test_setting_a_key_to_the_word_defaults_is_still_a_plain_write(tmp_path):
    """Not the packaged file: `--set KEY defaults` goes to the writer with the string."""
    code, out, err = run_cli(_project(tmp_path), "config", "--set", "lease.ttl_s", "defaults")
    assert code != 0 and out == ""
    assert "lease.ttl_s" in err and "goes with" not in err and "does not go with" not in err


@pytest.mark.parametrize("how", ["denied", "loop"])
def test_an_unstatable_path_reads_as_missing(tmp_path, monkeypatch, how):
    """`Path.is_file()` raises for a permission error or a symlink loop: never out of `current`."""
    folder = tmp_path / "default.d"
    monkeypatch.setattr(DT, "PACKAGED_DIR", folder)
    if how == "loop":
        folder.symlink_to(folder)
    else:
        folder.mkdir()
        (folder / "lease.toml").write_text("[lease]\n", "utf-8")

        def deny(_folder):
            raise PermissionError(13, "denied")

        monkeypatch.setattr(DT, "dropin_files", deny)
    assert DT.current() == ""
    assert DT.main(["--check"]) == 1


@pytest.mark.parametrize(
    ("section", "knob", "raw"),
    [("lease", "ttl_s", "true"), ("lease", "heartbeat_s", "false")],
    ids=["true-for-int", "false-for-int"],
)
def test_a_bool_for_an_int_knob_is_not_called_a_non_boolean(
    packaged, tmp_path, capsys, section, knob, raw
):
    path = tmp_path / "default.toml"
    path.write_text(f"[{section}]\n{knob} = {raw}\n", "utf-8")
    packaged(path)
    cfg = Config.load(None, env={})
    assert getattr(getattr(cfg, section), knob) == getattr(getattr(Config(), section), knob)
    err = capsys.readouterr().err
    assert f"{section}.{knob}" in err and "not a boolean" not in err


def test_write_without_defaults_leaves_the_packaged_file_alone(tmp_path):
    before = DT.on_disk()
    repo = _project(tmp_path)
    for argv in (("config", "--write"), ("config", "--set", "lease.ttl_s", "9", "--write")):
        assert run_cli(repo, *argv)[0] == 1
    assert DT.on_disk() == before


def test_a_file_that_is_not_a_regular_file_reads_as_missing_and_never_blocks(generated):
    """A FIFO at the path would block a read forever."""
    (generated / "lease.toml").unlink()
    os.mkfifo(generated / "lease.toml")
    assert "lease.toml" not in DT.on_disk() and DT.stale() == ["lease.toml"]


def test_printing_a_missing_or_undecodable_folder_fails_cleanly(tmp_path, monkeypatch):
    folder = tmp_path / "default.d"
    monkeypatch.setattr(DT, "PACKAGED_DIR", folder)
    assert API.configure(tmp_path, API.ConfigEdit(defaults=True)).exit == 1  # missing
    folder.mkdir()
    (folder / "lease.toml").write_bytes(b"\xff")
    assert API.configure(tmp_path, API.ConfigEdit(defaults=True)).exit == 0  # replaced, printed


def test_an_int_for_a_bool_knob_is_a_bad_value_not_an_equal_one(packaged, tmp_path, capsys):
    """`False == 0` in Python, and TOML has no such equality."""
    knob = next(f.name for f in dataclasses.fields(Config().lease) if f.type == "bool")
    path = tmp_path / "default.toml"
    path.write_text(f"[lease]\n{knob} = {int(getattr(Config().lease, knob))}\n", "utf-8")
    packaged(path)
    cfg = Config.load(None, env={})
    assert isinstance(getattr(cfg.lease, knob), bool)
    assert f"lease.{knob}" in capsys.readouterr().err


def test_the_foreign_gate_tables_are_passed_over_by_design():
    """`[gate.*]` is `Config._FOREIGN_TABLES`: another reader owns it, so it is not drift."""
    assert "gate" in Config._FOREIGN_TABLES and "gate" in _shipped()


def test_key_drift_points_at_the_repair(packaged, tmp_path, capsys):
    path = tmp_path / "default.toml"
    path.write_text("[lease]\nno_such_knob = 1\n", "utf-8")
    packaged(path)
    Config.load(None, env={})
    assert "pins regenerate --only default-toml" in capsys.readouterr().err


def test_the_cli_prints_the_file_whole(tmp_path):
    code, out, _err = run_cli(_project(tmp_path), "config", "defaults")
    assert code == 0
    assert out.rstrip("\n") == DT.render().rstrip("\n")


def test_write_regenerates_inside_the_tree(tmp_path, monkeypatch):
    folder = tmp_path / "ddflow" / "templates" / "default.d"
    folder.mkdir(parents=True)
    (folder / "lease.toml").write_text("stale\n", "utf-8")
    monkeypatch.setattr(DT, "PACKAGED_DIR", folder)
    out = API.configure(tmp_path, API.ConfigEdit(defaults=True, write=True))
    assert out.exit == 0 and out.data["changed"] is True
    assert DT.stale() == []
    again = API.configure(tmp_path, API.ConfigEdit(defaults=True, write=True))
    assert again.data["changed"] is False


def test_a_drift_warning_names_the_layout_that_was_read(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "default.d"
    folder.mkdir()
    (folder / "lease.toml").write_text("[lease]\nno_such_knob = 1\n", "utf-8")
    monkeypatch.setattr(_packaged, "PACKAGED_DIR", folder)
    _packaged.packaged.cache_clear()
    _packaged._SAID.clear()
    try:
        Config.load(None, env={})
    finally:
        _packaged.packaged.cache_clear()
        _packaged._SAID.clear()
    err = capsys.readouterr().err
    assert str(folder) in err and "default.toml" not in err
