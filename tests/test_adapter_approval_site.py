"""ApprovalSite conformance plus the real adapter's fail-closed layer contract."""

from __future__ import annotations

import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from ddflow.adapters.approval_site import SystemApprovalSite
from ddflow.adapters.fakes import approval_site as fake_module
from ddflow.adapters.fakes.approval_site import FakeApprovalSite
from ddflow.config import Config


def _cases(site):
    cfg = Config()
    layer = Path(__file__)
    assert site.forbidden(cfg, [], lambda path: {}) is False
    assert (
        site.forbidden(cfg, [layer], lambda path: {"approvals": {"forbid_chat_for_t3": True}})
        is True
    )
    assert site.forbidden(cfg, [layer], lambda path: {"approvals": []}) is True
    cfg.approvals.forbid_chat_for_t3 = True
    assert (
        site.forbidden(cfg, [layer], lambda path: {"approvals": {"forbid_chat_for_t3": False}})
        is True
    )


def _real(monkeypatch):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    return SystemApprovalSite()


CONFORMANCE = {"ApprovalSite": {"real": _real, "cases": _cases}}


def test_system_site_fails_closed_on_a_dangling_layer_and_a_read_error(tmp_path, monkeypatch):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    cfg = Config()
    broken = tmp_path / "broken"
    broken.symlink_to(tmp_path / "missing")

    def unused(path):
        raise AssertionError("a dangling layer must not reach the loader")

    assert SystemApprovalSite().forbidden(cfg, [broken], unused) is True

    permission_error = tmp_path / "permission-error"
    permission_error.touch()

    def unreadable(path):
        raise OSError("permission denied")

    assert SystemApprovalSite().forbidden(cfg, [permission_error], unreadable) is True
    assert (
        SystemApprovalSite().forbidden(cfg, [permission_error], lambda path: {"approvals": "yes"})
        is True
    )


@pytest.mark.parametrize("malformed", ["yes", False, 0, "", []])
def test_system_site_rejects_falsy_malformed_layer_tables(tmp_path, monkeypatch, malformed):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    layer = tmp_path / "layer.toml"
    layer.touch()
    site = SystemApprovalSite()
    assert site.forbidden(Config(), [layer], lambda path: {"approvals": malformed}) is True


def test_system_site_loads_and_honors_well_formed_layer_values(tmp_path, monkeypatch):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    layer = tmp_path / "approval-layer.toml"
    layer.touch()
    calls = []

    def load(path):
        calls.append(path)
        return {"approvals": {"forbid_chat_for_t3": load.answer}}

    load.answer = True
    site = SystemApprovalSite()
    cfg = Config()
    assert site.forbidden(cfg, [layer], load) is True
    load.answer = False
    assert site.forbidden(cfg, [layer], load) is False
    assert calls == [layer, layer]


def test_fake_config_dependency_does_not_import_aggregate_configuration():
    import ast
    import inspect

    imports = [
        (node.module, node.level)
        for node in ast.walk(ast.parse(inspect.getsource(fake_module)))
        if isinstance(node, ast.ImportFrom) and any(alias.name == "Config" for alias in node.names)
    ]
    assert imports == []
    assert FakeApprovalSite.forbidden.__annotations__["cfg"] == "Any"

    path = fake_module.__file__
    assert path.replace("\\", "/").endswith("ddflow/adapters/fakes/approval_site.py")


def test_fake_can_override_the_merged_value_without_ambient_monkeypatches():
    cfg = Config()
    assert FakeApprovalSite(result=True).forbidden(cfg, [], lambda path: {}) is True
    cfg.approvals.forbid_chat_for_t3 = True
    assert FakeApprovalSite(result=False).forbidden(cfg, [], lambda path: {}) is False


def test_fake_honors_supplied_layer_tightening_without_ambient_access():
    cfg = Config()
    cfg.approvals.forbid_chat_for_t3 = False
    layer = Path("layer.toml")
    calls = []

    def load(path):
        calls.append(path)
        return {"approvals": {"forbid_chat_for_t3": True}}

    assert FakeApprovalSite().forbidden(cfg, [layer], load) is True
    assert calls == [layer]
    assert FakeApprovalSite(result=False).forbidden(cfg, [layer], load) is False
    assert FakeApprovalSite().forbidden(cfg, [], lambda path: {}) is False


@pytest.mark.parametrize("value", ["true", "false", 1, 0, None, [], "yes"])
def test_non_boolean_layer_restrictions_fail_closed(tmp_path, monkeypatch, value):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    layer = tmp_path / "malformed-boolean.toml"
    layer.touch()
    loaded = {"approvals": {"forbid_chat_for_t3": value}}
    for site in (SystemApprovalSite(), FakeApprovalSite()):
        assert site.forbidden(Config(), [layer], lambda path: loaded.copy()) is True

    layer_value = {"approvals": {"forbid_chat_for_t3": False}}
    for site in (SystemApprovalSite(), FakeApprovalSite()):
        assert site.forbidden(Config(), [layer], lambda path: layer_value.copy()) is False


def test_restrictive_base_config_is_not_weakened_by_a_permissive_layer(tmp_path, monkeypatch):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    layer = tmp_path / "permissive-layer.toml"
    layer.touch()
    cfg = Config()
    cfg.approvals.forbid_chat_for_t3 = True
    data = {"approvals": {"forbid_chat_for_t3": False}}
    for site in (SystemApprovalSite(), FakeApprovalSite()):
        assert site.forbidden(cfg, [layer], lambda path: data.copy()) is True


@pytest.mark.skipif(
    os.name != "posix", reason="POSIX dangling parent symlink semantics are required"
)
def test_a_dangling_layer_parent_link_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    parent = tmp_path / "dangling-parent"
    parent.symlink_to(tmp_path / "missing-directory", target_is_directory=True)
    layer = parent / "layer.toml"
    assert (
        SystemApprovalSite().forbidden(
            Config(), [layer], lambda path: {"approvals": {"forbid_chat_for_t3": True}}
        )
        is True
    )

    parent.unlink()
    plain_missing = tmp_path / "not-declared.toml"
    assert (
        SystemApprovalSite().forbidden(
            Config(), [plain_missing], lambda path: {"approvals": {"forbid_chat_for_t3": True}}
        )
        is False
    )


def _replacement_layer_before_open(filename):
    path = Path(filename)
    real_open = os.open
    raced = False

    def replace_before_open(candidate, *args, **kwargs):
        nonlocal raced
        if not raced and Path(candidate) == path:
            raced = True
            path.unlink()
            os.mkfifo(path)
        return real_open(candidate, *args, **kwargs)

    def unused(candidate):
        raise AssertionError("a replaced non-regular layer must not reach the loader")

    with patch.object(os, "open", replace_before_open):
        assert SystemApprovalSite().forbidden(Config(), [path], unused) is False
    assert raced


@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO semantics are required")
def test_a_regular_file_becoming_fifo_is_skipped_without_blocking(tmp_path, monkeypatch):
    monkeypatch.delenv("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", raising=False)
    layer = tmp_path / "layer.toml"
    layer.write_text("", encoding="utf-8")
    process = multiprocessing.get_context("fork").Process(
        target=_replacement_layer_before_open, args=(str(layer),)
    )
    process.start()
    process.join(0.75)
    try:
        assert not process.is_alive(), "FIFO replacement blocked the layer reader"
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
        process.join()
