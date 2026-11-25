"""Regression coverage for B-config-set-leading-brace."""

from ddflow.api.setup import config as AS


def test_config_set_preserves_a_leading_brace_string(repo):
    """A template that starts with a token is text, not an inline TOML table."""
    out = AS.configure(repo, AS.ConfigEdit(set="ids.bug", value="{prefix}-{seq}"))
    assert out.exit == 0, out.reason
    assert out.data["literal"] == '"{prefix}-{seq}"'

    read = AS.configure(repo, AS.ConfigEdit(filter="ids.bug"))
    assert read.exit == 0, read.reason
    assert [(row["key"], row["value"]) for row in read.data["rows"]] == [
        ("ids.bug", "{prefix}-{seq}")
    ]
