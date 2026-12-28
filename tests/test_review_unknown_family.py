"""A finding is set aside over a clean independent review only when it comes from the author's OWN
family (B4e4f93646a; operator, Qe6ded0c7a2): nothing shows that a reviewer of unknown family is it."""

from __future__ import annotations

import pytest
from test_review_identifying_reviewer import (
    _ev,
    _setup_same_family_finding_cross_family_clean,
    api,
)

from ddflow.config import Config


@pytest.mark.parametrize("family", ["", "unknown", "deepseek"])
def test_only_a_finding_of_the_authors_own_family_is_set_aside(repo, tmp_path, family):
    _setup_same_family_finding_cross_family_clean(repo, tmp_path)
    panel = repo / ".ddflow" / "config.toml"
    text = panel.read_text()
    own = 'model = "deepseek-chat"\nfamily = "deepseek"\n'
    assert text.count(own) == 1
    stated = f'family = "{family}"\n' if family else ""
    if family != "deepseek":
        panel.write_text(text.replace(own, f'model = "acme-coder-9"\n{stated}'))
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    ev = _ev(repo)
    if family == "deepseek":
        assert out.data["outcome"] == "passed" and ev["same_family_discounted"]["findings"] == 1
    else:
        assert out.data["outcome"] == "failed", out.data
        assert "same_family_discounted" not in ev


@pytest.mark.parametrize("family", ["", "deepseek"])
def test_nothing_is_set_aside_when_the_authors_family_is_unknown(
    repo, tmp_path, family, monkeypatch
):
    """Two unknown families are not the same one: without the author's, no finding is its own."""
    monkeypatch.delenv("DDFLOW_AUTHOR_MODEL", raising=False)
    _setup_same_family_finding_cross_family_clean(repo, tmp_path)
    panel = repo / ".ddflow" / "config.toml"
    text = panel.read_text().replace('[agent]\nfamily = "deepseek"\n', "")
    if not family:
        text = text.replace(
            'model = "deepseek-chat"\nfamily = "deepseek"\n', 'model = "acme-coder-9"\n'
        )
    panel.write_text(text)
    assert Config.load(repo).agent.family != "deepseek"
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "failed", out.data
    assert "same_family_discounted" not in _ev(repo)
