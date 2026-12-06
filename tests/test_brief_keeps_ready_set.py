"""A truncated brief still tells the reader what work is ready."""

from ddflow.config import Config
from ddflow.core.budget import chars_for
from ddflow.core.records import Item, State
from ddflow.core.schedule import plan
from ddflow.services.leases.model import Recovery
from ddflow.views import markdown


def test_truncated_brief_keeps_a_compact_queue_summary():
    state = State()
    state.items["T1"] = Item(id="T1", kind="task", title="ready fixture", globs=["one.py"])
    state.items["T2"] = Item(id="T2", kind="task", title="dependent fixture", needs=["T1"])
    cfg = Config()
    cfg.session.brief_max_tokens = 1200
    reserve = 1020
    recovery = [
        Recovery(
            item=f"P{i}",
            holder="prior",
            kind="orphan_worktree",
            salvageable=True,
            advice="inspect saved patch and follow normal recovery",
            unmerged_commits=1,
        )
        for i in range(6)
    ]
    lessons = [{"id": "L1", "title": "lesson", "rule": "Use the ready list for the next item."}]

    text = markdown.brief(
        state, cfg, plan(state, cfg), reserve=reserve, recovery=recovery, lessons=lessons
    )

    assert "RESUME" in text
    assert "brief truncated" in text
    assert "Ready now: 1 (T1)" in text
    assert "Blocked: 1" in text
    assert "`ddflow next --blocked`" in text and "`ddflow recall`" in text
    assert len(text) <= chars_for(cfg.session.brief_max_tokens - reserve)
