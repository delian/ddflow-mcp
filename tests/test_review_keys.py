"""A reviewer with no explicit ``api_key_env`` uses its client's standard variable.

Regression coverage for B0035346199. Every key is a planted fake, never a real credential.
"""

from __future__ import annotations

import pytest

from ddflow.api import review as API
from ddflow.services import review as RV
from ddflow.services import review_keys as RK

FAKE = "sk-fake-B0035346199"


@pytest.mark.parametrize("env_name", ["ANTHROPIC_API_KEY", "GEMINI_API_KEY"])
def test_default_env_is_read_from_a_preflight_environment(env_name):
    got = RK.resolve_key("", default_env=env_name, environ={env_name: FAKE})
    assert got.value == FAKE
    assert got.source == "env"
    assert not got.reason


@pytest.mark.parametrize("ambient", ["sk-fake-ambient", "not a key\n"])
def test_explicit_key_file_wins_over_the_implicit_default(tmp_path, ambient):
    path = tmp_path / "reviewer.key"
    path.write_text(FAKE + "\n")
    path.chmod(0o600)
    got = RK.resolve_key(
        "",
        str(path),
        default_env="GEMINI_API_KEY",
        environ={"GEMINI_API_KEY": ambient},
    )
    assert got.value == FAKE
    assert got.source == "file"
    assert not got.reason


def test_unusable_key_file_falls_back_to_the_implicit_default(tmp_path):
    got = RK.resolve_key(
        "",
        str(tmp_path / "missing.key"),
        default_env="GEMINI_API_KEY",
        environ={"GEMINI_API_KEY": FAKE},
    )
    assert got.value == FAKE
    assert got.source == "env"
    assert not got.reason


@pytest.mark.parametrize(
    ("kind", "env_name", "header", "body"),
    [
        (
            "anthropic",
            "ANTHROPIC_API_KEY",
            "x-api-key",
            {"content": [{"type": "text", "text": "STATUS: NO FINDINGS"}]},
        ),
        (
            "gemini",
            "GEMINI_API_KEY",
            "x-goog-api-key",
            {"candidates": [{"content": {"parts": [{"text": "STATUS: NO FINDINGS"}]}}]},
        ),
    ],
)
def test_reviewer_without_api_key_env_uses_the_kind_default(
    monkeypatch, kind, env_name, header, body
):
    monkeypatch.setenv(env_name, FAKE)
    sent = []

    def post(url, payload, headers, timeout_s):
        sent.append(headers)
        return body, ""

    monkeypatch.setattr(RV, "_post_json", post)
    rev = RV.Reviewer(name="r", kind=kind, base_url="https://example.invalid", model="m")
    content, err = RV._chat(rev, "s", "u", 5)
    assert (content, err) == ("STATUS: NO FINDINGS", "")
    assert sent[0][header] == FAKE
    assert rev.api_key() == FAKE


@pytest.mark.parametrize(
    ("kind", "env_name"),
    [("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY")],
)
def test_reviewers_list_reports_the_kind_default(monkeypatch, tmp_path, kind, env_name):
    local = tmp_path / ".ddflow" / "local"
    local.mkdir(parents=True)
    (local / "reviewers.toml").write_text(
        '[[reviewer]]\nname = "r"\n'
        f'kind = "{kind}"\nmodel = "m"\nbase_url = "http://example.invalid/v1"\n'
    )
    monkeypatch.setenv(env_name, FAKE)
    present = API.reviewers_list(tmp_path)
    assert present.data["reviewers"][0]["key"] == "env var"
    assert present.data["no_key"] == []
    assert FAKE not in str(present.data)

    monkeypatch.delenv(env_name)
    missing = API.reviewers_list(tmp_path)
    assert missing.data["reviewers"][0]["key"].startswith("UNAVAILABLE")
    assert missing.data["no_key"] == ["r"]
