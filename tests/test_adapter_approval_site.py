"""ApprovalSite conformance plus the real adapter's fail-closed layer contract."""

from __future__ import annotations

import pytest

from ddflow.adapters.approval_site import SystemApprovalSite
from ddflow.adapters.fakes import approval_site as fake_module
from ddflow.adapters.fakes.approval_site import FakeApprovalSite
from ddflow.config import Config


def _cases(site):
    cfg = Config()
    assert site.forbidden(cfg, [], lambda path: {}) is False
    cfg.approvals.forbid_chat_for_t3 = True
    assert site.forbidden(cfg, [], lambda path: {}) is True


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


def test_fake_config_type_reference_names_the_root_config():
    import ast
    import inspect

    imports = [
        (node.module, node.level)
        for node in ast.walk(ast.parse(inspect.getsource(fake_module)))
        if isinstance(node, ast.ImportFrom) and any(alias.name == "Config" for alias in node.names)
    ]
    assert imports == [("config", 3)]

    path = fake_module.__file__
    assert path.replace("\\", "/").endswith("ddflow/adapters/fakes/approval_site.py")


def test_fake_can_override_the_merged_value_without_ambient_monkeypatches():
    cfg = Config()
    assert FakeApprovalSite(result=True).forbidden(cfg, [], lambda path: {}) is True
    cfg.approvals.forbid_chat_for_t3 = True
    assert FakeApprovalSite(result=False).forbidden(cfg, [], lambda path: {}) is False
