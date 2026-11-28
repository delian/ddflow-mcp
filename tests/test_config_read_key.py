"""`ddflow config KEY` (no value) reads the key: its effective value and the layer that set it
(B667022a1bb).

It answered "a value alone sets nothing: ddflow config KEY VALUE [--local]" and showed nothing, so
the value had to be found with grep in the config files.
"""

from __future__ import annotations

import json

from conftest import run_cli


def test_a_key_alone_prints_its_value_and_layer(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "config", "lease.ttl_s", "4321")[0] == 0
    code, out, err = run_cli(repo, "config", "lease.ttl_s")
    assert code == 0, out + err
    assert "lease.ttl_s = 4321" in out and "[file]" in out, out
    assert "sets nothing" not in out + err


def test_a_default_key_says_it_is_the_default(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "config", "tree.depth")
    assert code == 0, out + err
    assert out.strip().startswith("tree.depth = 3") and "[default]" in out, out


def test_the_json_answer_names_key_value_and_layer(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "--json", "config", "tree.depth")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["key"] == "tree.depth" and body["value"] == 3 and body["layer"] == "default", body


def test_an_unknown_key_is_refused_with_the_read_route(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "config", "lease.no_such_knob")
    assert code == 1, out + err
    assert "lease.no_such_knob" in err and "config --filter" in err, err


def test_origin_reads_without_a_local_layer(repo):
    """Bd0529f454d: `config --origin` crashed reading a missing .ddflow/local/config.toml."""
    run_cli(repo, "init")
    local = repo / ".ddflow" / "local" / "config.toml"
    if local.exists():
        local.unlink()
    code, out, err = run_cli(repo, "config", "--filter", "tree.depth", "--origin")
    assert code == 0 and "tree.depth" in out, out + err


def test_an_env_value_names_its_layer_and_no_losing_file_line(repo, monkeypatch):
    run_cli(repo, "init")
    assert run_cli(repo, "config", "tree.depth", "1")[0] == 0
    monkeypatch.setenv("DDFLOW_TREE_DEPTH", "5")
    code, out, err = run_cli(repo, "config", "tree.depth")
    assert code == 0, out + err
    assert "tree.depth = 5" in out and "[env]" in out and "(from" not in out, out


def test_a_renamed_keys_old_spelling_reads_the_current_key(repo, monkeypatch, capsys):
    """In process (the rename map is patched): an old key reads the current one."""
    from ddflow.config import RENAMED
    from ddflow.surfaces.cli import main

    run_cli(repo, "init")
    monkeypatch.setitem(RENAMED, "tree.old_depth", ("tree.depth", "0.1.0", "0.9.0"))
    capsys.readouterr()
    try:
        code = main(["--repo", str(repo), "config", "tree.old_depth"])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    assert code in (0, None) and "tree.depth = 3" in out.out, out


def test_a_strict_fallback_from_the_local_file_names_that_file(repo):
    run_cli(repo, "init")
    local = repo / ".ddflow" / "local" / "config.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text('[triggers]\nmax_fires_per_hour = "ten"\n')
    code, out, err = run_cli(repo, "config", "triggers.max_fires_per_hour")
    assert code == 0, out + err
    assert "local (strictest fallback)" in out and "local/config.toml" in out, out
