"""The shared drop-in directory reader and the packaged layer's two layouts (CFG-defaults-d-loader).

`read_dropin_dir` is the one reader for a directory of `*.toml` files (the systemd `.d`
model): sorted by name, one table owned by one file, a failure naming file and line. The
packaged layer reads `templates/default.d/` and falls back to the single `default.toml`;
the same content must load the same values in either layout.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest

from ddflow.config import Config, _packaged
from ddflow.config_sections import _layers as L
from ddflow.views import default_toml as DT

LOAD_BUDGET_MS = 25.0


def _put(d: Path, name: str, text: str) -> None:
    d.mkdir(exist_ok=True)
    (d / name).write_text(text, "utf-8")


def _split(text: str, into: Path) -> list[str]:
    """Split a rendered default.toml into one file per top-level table (`[gate.x]` per id)."""
    blocks: dict[str, list[str]] = {}
    key = "_header"
    for line in text.splitlines():
        m = re.match(r"\[([^\].]+)(?:\.([^\]]+))?\]", line)
        if m:
            key = m.group(1) if m.group(1) != "gate" else f"gate-{m.group(2)}"
        blocks.setdefault(key, []).append(line)
    for name, lines in blocks.items():
        _put(into, f"{name}.toml", "\n".join(lines) + "\n")
    return sorted(blocks)


# -- read_dropin_dir -------------------------------------------------------------------------


def test_files_are_read_in_name_order_and_merged_by_table(tmp_path):
    _put(tmp_path, "20-b.toml", "[b]\nx = 2\n")
    _put(tmp_path, "10-a.toml", "[a]\nx = 1\n")
    got = L.read_dropin_dir(tmp_path)
    assert got == {"a": {"x": 1}, "b": {"x": 2}}
    assert list(got) == ["a", "b"]


def test_a_missing_directory_reads_as_empty_and_non_toml_files_are_ignored(tmp_path):
    assert L.read_dropin_dir(tmp_path / "none") == {}
    _put(tmp_path, "notes.txt", "[a]\n")
    assert L.read_dropin_dir(tmp_path) == {}


def test_a_table_defined_in_two_files_is_an_error_naming_both(tmp_path):
    _put(tmp_path, "a.toml", "[lease]\nttl_s = 1\n")
    _put(tmp_path, "b.toml", "[lease]\nother = 2\n")
    with pytest.raises(L.DropinError) as e:
        L.read_dropin_dir(tmp_path)
    assert "a.toml" in str(e.value) and "b.toml" in str(e.value) and "lease" in str(e.value)


def test_sibling_subtables_of_a_container_in_two_files_merge(tmp_path):
    _put(tmp_path, "gate-a.toml", "[gate.a]\nx = 1\n")
    _put(tmp_path, "gate-b.toml", "[gate.b]\nx = 2\n")
    assert L.read_dropin_dir(tmp_path) == {"gate": {"a": {"x": 1}, "b": {"x": 2}}}


def test_a_table_and_its_subtable_may_live_in_different_files(tmp_path):
    _put(tmp_path, "01.toml", '[gate]\nmode = "strict"\n')
    _put(tmp_path, "02.toml", "[gate.a]\nx = 1\n")
    assert L.read_dropin_dir(tmp_path) == {"gate": {"mode": "strict", "a": {"x": 1}}}


def test_a_dotted_quoted_key_does_not_confuse_which_file_owns_a_table(tmp_path):
    _put(tmp_path, "01.toml", "[a.b]\nx = 1\n")
    _put(tmp_path, "02.toml", '["a.b"]\ny = 1\n')
    _put(tmp_path, "03.toml", "[a.b]\nz = 1\n")
    with pytest.raises(L.DropinError) as e:
        L.read_dropin_dir(tmp_path)
    assert "01.toml" in str(e.value) and "03.toml" in str(e.value)


def test_merge_mode_lets_the_later_file_win(tmp_path):
    _put(tmp_path, "10.toml", "[lease]\nttl_s = 1\nother = 2\n")
    _put(tmp_path, "20.toml", "[lease]\nttl_s = 9\n")
    got = L.read_dropin_dir(tmp_path, same_table="merge")
    assert got == {"lease": {"ttl_s": 9, "other": 2}}


def test_a_parse_failure_names_the_file_and_the_line(tmp_path):
    _put(tmp_path, "ok.toml", "[a]\nx = 1\n")
    _put(tmp_path, "bad.toml", "[b]\nx = 1\ny = = 2\n")
    with pytest.raises(L.DropinError) as e:
        L.read_dropin_dir(tmp_path)
    assert "bad.toml" in str(e.value) and "line 3" in str(e.value)


def test_a_conflicted_file_is_refused_as_a_config_conflict(tmp_path):
    _put(tmp_path, "a.toml", "[a]\nx = 1\n<<<<<<< ours\n=======\n>>>>>>> theirs\n")
    with pytest.raises(L.ConfigConflict):
        L.read_dropin_dir(tmp_path)


# -- the packaged layer: both layouts say the same -------------------------------------------


@pytest.fixture
def layout(monkeypatch):
    def use(single: Path, dropin: Path) -> None:
        monkeypatch.setattr(_packaged, "PACKAGED_DEFAULTS", single)
        monkeypatch.setattr(_packaged, "PACKAGED_DIR", dropin)
        _packaged.packaged.cache_clear()
        _packaged._SAID.clear()

    yield use
    _packaged.packaged.cache_clear()
    _packaged._SAID.clear()


def test_the_two_layouts_load_the_same_values_for_every_section(tmp_path, layout):
    text = DT.render()
    single = tmp_path / "default.toml"
    single.write_text(text, "utf-8")
    d = tmp_path / "default.d"
    names = _split(text, d)
    assert len(names) > 30
    assert L.read_dropin_dir(d) == L.read_toml(single)

    layout(single, tmp_path / "absent.d")
    one = Config()
    _packaged.apply_packaged(one)
    layout(tmp_path / "absent.toml", d)
    many = Config()
    _packaged.apply_packaged(many)
    assert _packaged.packaged() == L.read_toml(single)
    for sec in one._sections():
        assert getattr(one, sec) == getattr(many, sec), sec


def test_a_changed_value_in_a_drop_in_is_what_loads_and_is_called_default(tmp_path, layout):
    d = tmp_path / "default.d"
    d.mkdir()
    (d / "lease.toml").write_text("[lease]\nttl_s = 4321\n", "utf-8")
    layout(tmp_path / "absent.toml", d)
    cfg = Config()
    _packaged.apply_packaged(cfg)
    assert cfg.lease.ttl_s == 4321


def test_the_directory_wins_over_the_single_file_when_both_exist(tmp_path, layout):
    single = tmp_path / "default.toml"
    single.write_text("[lease]\nttl_s = 1111\n", "utf-8")
    d = tmp_path / "default.d"
    d.mkdir()
    (d / "lease.toml").write_text("[lease]\nttl_s = 2222\n", "utf-8")
    layout(single, d)
    assert _packaged.packaged() == {"lease": {"ttl_s": 2222}}


def test_a_damaged_drop_in_warns_names_the_file_and_leaves_the_built_in_defaults(
    tmp_path, layout, capsys
):
    d = tmp_path / "default.d"
    d.mkdir()
    (d / "lease.toml").write_text("[lease]\nttl_s = = 1\n", "utf-8")
    layout(tmp_path / "absent.toml", d)
    assert _packaged.packaged() == {}
    assert "lease.toml" in capsys.readouterr().err


def _effective_values(cfg):
    return (
        tuple((sec, getattr(cfg, sec)) for sec in cfg._sections()),
        dict(cfg.sources),
    )


def _assert_parse_counts(reads, files, times, reason):
    assert sum(reads.values()) == len(files) * times, reason
    assert set(reads) == set(files)
    assert set(reads.values()) == {times}


def _assert_layer_stack(
    cfg, *, ttl, ttl_source, heartbeat, heartbeat_source, every_days, max_missed
):
    assert (cfg.lease.ttl_s, cfg.sources["lease.ttl_s"]) == (ttl, ttl_source)
    assert (cfg.lease.heartbeat_s, cfg.sources["lease.heartbeat_s"]) == (
        heartbeat,
        heartbeat_source,
    )
    assert (cfg.cadence.every_days, cfg.sources["cadence.every_days"]) == (
        every_days,
        "local",
    )
    assert (cfg.cadence.max_missed, cfg.sources["cadence.max_missed"]) == (
        max_missed,
        "env",
    )


def test_the_drop_in_load_cost_stays_inside_its_budget(tmp_path, layout, monkeypatch):
    """B1475dffe62: guard the 25 ms budget by parse count, not host wall time."""
    text = DT.render()
    d = tmp_path / "default.d"
    _split(text, d)
    layout(tmp_path / "absent.toml", d)
    files = L.dropin_files(d)
    assert len(files) > 30, "the synthetic fixture must exercise many parsed files"

    repo = tmp_path / "repo"
    (repo / ".ddflow" / "local").mkdir(parents=True)
    _put(repo / ".ddflow", "config.toml", "[lease]\nttl_s = 7000\nheartbeat_s = 42\n")
    _put(
        repo / ".ddflow" / "local",
        "config.toml",
        "[cadence]\nmax_missed = 5\nevery_days = 2\n",
    )
    env = {"DDFLOW_CADENCE_MAX_MISSED": "6"}

    reads = Counter()
    real_read = L._layer_text  # every read of a layer, joined or file by file

    def counted(path):
        if Path(path).parent == d:  # not the project's own two files
            reads[Path(path)] += 1
        return real_read(path)

    monkeypatch.setattr(L, "_layer_text", counted)
    real_packaged = _packaged.packaged

    # Fail-before control: disabling only the established decorator gives 5N reads.
    monkeypatch.setattr(
        _packaged,
        "packaged",
        _packaged.functools.lru_cache(maxsize=0)(real_packaged.__wrapped__),
    )
    _packaged.packaged.cache_clear()
    uncached = [Config.load(repo, env=env) for _ in range(5)]
    _assert_parse_counts(reads, files, 5, "disabling the cache must cause 5N reads")

    # Restore the production cache and clear that existing cache exactly once.
    monkeypatch.setattr(_packaged, "packaged", real_packaged)
    reads.clear()
    _packaged.packaged.cache_clear()
    cached = [Config.load(repo, env=env) for _ in range(5)]
    _assert_parse_counts(
        reads,
        files,
        1,
        f"five applies must parse each file once to preserve the {LOAD_BUDGET_MS} ms budget intent",
    )

    uncached_values = [_effective_values(cfg) for cfg in uncached]
    cached_values = [_effective_values(cfg) for cfg in cached]
    assert all(values == uncached_values[0] for values in uncached_values)
    assert all(values == cached_values[0] for values in cached_values)
    assert cached_values == uncached_values
    for cfg in (uncached[0], cached[0]):
        _assert_layer_stack(
            cfg,
            ttl=7000,
            ttl_source="file",
            heartbeat=42,  # project file over packaged
            heartbeat_source="file",
            every_days=2,  # machine-local over packaged
            max_missed=6,  # environment over machine-local
        )


def test_cache_invalidation_reloads_new_bytes_without_hiding_later_layer_changes(tmp_path, layout):
    d = tmp_path / "default.d"
    _put(d, "lease.toml", "[lease]\nttl_s = 4000\nheartbeat_s = 40\n")
    layout(tmp_path / "absent.toml", d)
    repo = tmp_path / "repo"
    (repo / ".ddflow" / "local").mkdir(parents=True)
    _put(repo / ".ddflow", "config.toml", "[lease]\nttl_s = 7000\n")
    _put(repo / ".ddflow" / "local", "config.toml", "[cadence]\nevery_days = 2\n")

    env = {"DDFLOW_CADENCE_MAX_MISSED": "6"}
    first = Config.load(repo, env=env)
    _assert_layer_stack(
        first,
        ttl=7000,
        ttl_source="file",
        heartbeat=40,
        heartbeat_source="default",
        every_days=2,
        max_missed=6,
    )

    # Later layers follow their latest bytes on every load, even before invalidation.
    _put(d, "lease.toml", "[lease]\nttl_s = 4100\nheartbeat_s = 41\n")
    _put(repo / ".ddflow", "config.toml", "[lease]\nttl_s = 7100\n")
    _put(repo / ".ddflow" / "local", "config.toml", "[cadence]\nevery_days = 3\n")
    env["DDFLOW_CADENCE_MAX_MISSED"] = "7"
    warm = Config.load(repo, env=env)
    _assert_layer_stack(
        warm,
        ttl=7100,
        ttl_source="file",
        heartbeat=40,  # per-process packaged cache is still warm
        heartbeat_source="default",
        every_days=3,
        max_missed=7,
    )

    _packaged.packaged.cache_clear()
    refreshed = Config.load(repo, env=env)
    _assert_layer_stack(
        refreshed,
        ttl=7100,
        ttl_source="file",
        heartbeat=41,
        heartbeat_source="default",
        every_days=3,
        max_missed=7,
    )

    # Replacing the layout source takes effect through the same explicit invalidation.
    replacement = tmp_path / "replacement.d"
    _put(replacement, "lease.toml", "[lease]\nttl_s = 4200\nheartbeat_s = 52\n")
    _put(repo / ".ddflow", "config.toml", "[lease]\nttl_s = 7200\n")
    _put(repo / ".ddflow" / "local", "config.toml", "[cadence]\nevery_days = 4\n")
    env["DDFLOW_CADENCE_MAX_MISSED"] = "8"
    layout(tmp_path / "absent.toml", replacement)
    replaced = Config.load(repo, env=env)
    _assert_layer_stack(
        replaced,
        ttl=7200,
        ttl_source="file",
        heartbeat=52,
        heartbeat_source="default",
        every_days=4,
        max_missed=8,
    )


def test_a_directory_named_like_a_drop_in_does_not_hide_the_single_file(tmp_path, layout):
    single = tmp_path / "default.toml"
    single.write_text("[lease]\nttl_s = 1111\n", "utf-8")
    d = tmp_path / "default.d"
    (d / "x.toml").mkdir(parents=True)
    layout(single, d)
    assert L.dropin_files(d) == []
    assert _packaged.packaged() == {"lease": {"ttl_s": 1111}}


def test_a_damaged_drop_in_warning_names_the_directory_not_the_single_file(
    tmp_path, layout, capsys
):
    d = tmp_path / "default.d"
    d.mkdir()
    (d / "lease.toml").write_text("[lease]\nttl_s = = 1\n", "utf-8")
    layout(tmp_path / "default.toml", d)
    _packaged.packaged()
    err = capsys.readouterr().err
    assert str(d) in err and "default.toml:" not in err


def test_an_unreadable_drop_in_directory_warns_and_leaves_the_built_in_defaults(
    tmp_path, layout, capsys, monkeypatch
):
    d = tmp_path / "default.d"
    d.mkdir()
    layout(tmp_path / "default.toml", d)

    def refuse(_directory):
        raise PermissionError(13, "Permission denied", str(d))

    monkeypatch.setattr(_packaged, "dropin_files", refuse)
    assert _packaged.packaged() == {}
    err = capsys.readouterr().err
    assert "Permission denied" in err and str(d) in err and "default.toml:" not in err


def test_the_conflict_names_the_file_that_defined_the_table_not_one_that_only_held_it(tmp_path):
    _put(tmp_path, "01.toml", "[a.b]\nx = 1\n")
    _put(tmp_path, "02.toml", "[a]\ny = 1\n")
    _put(tmp_path, "03.toml", "[a]\nz = 1\n")
    with pytest.raises(L.DropinError) as e:
        L.read_dropin_dir(tmp_path)
    assert "02.toml" in str(e.value) and "01.toml" not in str(e.value)


@pytest.mark.parametrize(
    ("name", "text", "says"),
    [
        ("lease.toml", "[lease]\nttl_s = = 1\n", "lease.toml"),
        ("other.toml", "[lease]\nttl_s = 2\n", "other.toml"),
        ("lease.toml", "<<<<<<< a\n[lease]\n=======\n>>>>>>> b\n", "lease.toml"),
    ],
    ids=["malformed", "table-twice", "conflict"],
)
def test_the_quick_read_of_all_files_still_names_the_one_at_fault(
    tmp_path, layout, capsys, name, text, says
):
    d = tmp_path / "default.d"
    _put(d, "agent.toml", '[agent]\nid = ""\n')
    _put(d, "lease.toml", "[lease]\nttl_s = 1\n")
    _put(d, name, text)
    layout(tmp_path / "default.toml", d)
    assert _packaged.packaged() == {}
    assert says in capsys.readouterr().err


def test_a_key_before_any_table_is_never_taken_into_the_file_before_it(tmp_path, layout):
    d = tmp_path / "default.d"
    _put(d, "a.toml", "[lease]\nttl_s = 7\n")
    _put(d, "b.toml", "heartbeat_s = 9\n")
    layout(tmp_path / "default.toml", d)
    assert _packaged.packaged() == {"lease": {"ttl_s": 7}, "heartbeat_s": 9}


@pytest.mark.parametrize(
    "second",
    ['[lease]\nttl_s = 7\nnote = """\n', '[lease]\nttl_s = 7\n"""\n[lease]\nheartbeat_s = 9\n'],
    ids=["gone", "partly-back"],
)
def test_an_open_string_never_swallows_the_file_after_it(tmp_path, layout, capsys, second):
    """Each file is bad TOML, and the two joined are good: the second would vanish in a string."""
    d = tmp_path / "default.d"
    _put(d, "agent.toml", '[agent]\nid = """open\n')
    _put(d, "lease.toml", second)
    layout(tmp_path / "default.toml", d)
    assert _packaged.packaged() == {}
    assert "agent.toml" in capsys.readouterr().err


def test_a_file_that_is_no_text_is_named(tmp_path, layout, capsys):
    d = tmp_path / "default.d"
    _put(d, "agent.toml", '[agent]\nid = ""\n')
    (d / "lease.toml").write_bytes(b'[lease]\nnote = "\xff"\n')
    layout(tmp_path / "default.toml", d)
    assert _packaged.packaged() == {}
    assert "lease.toml" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("[a]\nx = [\n", "[1]\n]\ny = 2\n"),
        ("[a]\nk = [\n1,", "[2]\n]"),
        ("[[x]]\na = 1\n", "[[x]]\nb = 2\n"),
        ("[a]\nx = 1\n", "y = 2\n"),
        ('[a]\nx = """\n', '[b]\ny = """\n'),
        ('[a]\nx = """\n', '"""\n[ddflow-file-1]\n'),
        ('[a]\nx = """\n', '"""\n["\\u0064dflow-file-1"]\n'),
        ("[a]\nx = '''\n", "'''\n[ddflow-file-1]\n"),
    ],
    ids=[
        "open-array",
        "open-array-with-items",
        "table-list-in-two",
        "key-before-table",
        "string",
        "marker-written-in-a-file",
        "marker-written-with-an-escape",
        "marker-after-a-literal-string",
    ],
)
def test_what_only_reads_joined_is_left_to_the_reader_of_single_files(tmp_path, first, second):
    """The joined text of each pair is good TOML, yet the files do not say that one by one."""
    (tmp_path / "a.toml").write_text(first)
    (tmp_path / "b.toml").write_text(second)
    assert L.read_joined(L.dropin_files(tmp_path)) == {}
