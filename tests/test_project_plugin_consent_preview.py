"""B-project-plugin-digest-excludes-data: the consent preview shows the rendered data.

The consent digest stays the TEMPLATE's (operator decision 2026-12-06: no re-approval when the
launcher path changes; existing grants stay valid). What changes is what the person READS before
approving: the launcher argv, event names and timeout that will be written into the file.
"""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.api import lane_views as LV
from ddflow.api.setup import hooks_agents as H
from ddflow.api.setup import hooks_plugin as HP
from ddflow.services.swarm import projectplugin as PP

LAUNCH = [{"argv": ["/opt/odd/ddflow-launcher", "hooks", "run"], "env": {"PYTHONPATH": "/x"}}]
EVENTS = {"stop": "session.idle", "pre_tool": "tool.execute.before"}


def test_the_data_preview_names_launcher_events_and_timeout():
    text = PP.data_preview(LAUNCH, "kilo", EVENTS, 7)
    assert "/opt/odd/ddflow-launcher" in text and "session.idle" in text
    assert "tool.execute.before" in text and "7" in text and "kilo" in text


def test_the_digest_does_not_move_with_the_data():
    before = PP.digest()
    PP.data_preview(LAUNCH, "kilo", EVENTS, 7)
    assert PP.digest() == before
    assert PP.canon("a", "kilo").state == PP.canon("a", "kilo", data="x").state


def test_the_consent_request_carries_the_data_beside_the_template():
    c = PP.canon("impl-x", "kilo", data=PP.data_preview(LAUNCH, "kilo", EVENTS, 7))
    assert (
        "/opt/odd/ddflow-launcher" in dict(c.args)["preview"]
        and "ddflow project hook" in dict(c.args)["preview"]
    )
    assert dict(c.args)["plugin_digest"] == PP.digest()


def test_the_refusal_of_install_shows_the_data_that_would_be_written(tmp_path):
    out = H._harness_hooks(tmp_path, "install", "kilo")
    assert out.exit == 3
    first = HP.launchers()[0]["argv"][0]
    assert first in out.data["message"] and "session.idle" in out.data["message"]


def test_the_approve_route_builds_its_request_with_the_data(monkeypatch):
    seen = {}

    def stamp(log, cfg, canon_of, agent, approval, note):
        seen["canon"] = canon_of("impl-x")

    monkeypatch.setattr(LV, "_stamp", stamp)
    cfg = SimpleNamespace(hooks=SimpleNamespace(plugin_timeout_s=9))
    LV._plugin_consent(
        "project-plugin:kilo", cfg, SimpleNamespace(), "impl-x", mod=PP, what="project"
    )
    preview = dict(seen["canon"].args)["preview"]
    assert HP.launchers()[0]["argv"][0] in preview and "timeout:  9 s" in preview


def test_a_descriptor_the_plugin_cannot_render_gives_no_preview_data_not_a_traceback(monkeypatch):
    def boom(h, cfg):
        raise ValueError("maps none of the routed events")

    monkeypatch.setattr(HP, "consent_data", boom)
    assert (
        LV._project_data("kilo", SimpleNamespace(hooks=SimpleNamespace(plugin_timeout_s=9))) == ""
    )
