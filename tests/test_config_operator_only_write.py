"""Bug Bd20ccd8a08: operator-only knobs cannot be written to the committed file layer.

`Config.load` refuses `operator_only` knobs in the committed `.ddflow/config.toml` (`file`
layer), because a cloned project must not set them. `Config.check` runs with `source="check"`
and must enforce the same rule when validating the `file` layer so a write never leaves
the committed config unloadable.
"""

from __future__ import annotations

import pytest
from conftest import run_cli

from ddflow.config import Config, InvalidValue
from ddflow.config._decls import _OPERATOR_ONLY
from ddflow.services import approval as AP
from ddflow.services import configwrite as CW


@pytest.fixture(autouse=True)
def _unmarked_operator(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def test_cli_refuses_operator_only_knob_in_committed_file_and_keeps_repo_loadable(repo):
    code, _out, err = run_cli(repo, "config", "premerge.enabled", "false")
    assert code == 3, err
    assert "operator-only" in err, err
    assert not (repo / ".ddflow" / "config.toml").exists()

    # Subsequent commands still load config cleanly.
    status_code, _sout, serr = run_cli(repo, "status")
    assert status_code == 0, serr


@pytest.mark.parametrize(
    "edit",
    [
        CW.SetPairs([("premerge.enabled", "false")]),
        CW.AppendText("[premerge]\nenabled = false\n"),
        CW.Block("[premerge]\nenabled = false\n"),
    ],
    ids=["set_pairs", "append_text", "block"],
)
def test_apply_edit_refuses_operator_only_in_file_layer(repo, edit):
    res = CW.apply_edit(repo, edit, layer="file", person=True)
    assert isinstance(res.error, CW.KeyRefused), res
    assert "operator-only" in res.error, res.error
    assert not (repo / ".ddflow" / "config.toml").exists()


def test_every_operator_only_knob_is_refused_in_file_layer(repo):
    assert _OPERATOR_ONLY, "expected at least one operator_only knob"
    cfg = Config()
    for key in sorted(_OPERATOR_ONLY):
        sec, knob = key.split(".", 1)
        val = getattr(getattr(cfg, sec), knob)
        res = CW.apply_edit(repo, CW.SetPairs([(key, val)]), layer="file", person=True)
        assert isinstance(res.error, CW.KeyRefused), (key, res)
        assert "operator-only" in res.error, (key, res.error)
    assert not (repo / ".ddflow" / "config.toml").exists()


def test_local_layer_still_accepts_operator_only_knob(repo):
    code, _out, err = run_cli(repo, "config", "--set", "premerge.enabled", "false", "--local")
    assert code == 0, err
    assert Config.load(repo).premerge.enabled is False


def test_config_check_distinguishes_file_and_local_layers():
    with pytest.raises(InvalidValue, match="operator-only"):
        Config.check({"premerge": {"enabled": False}}, layer="file")
    Config.check({"premerge": {"enabled": False}}, layer="local")
