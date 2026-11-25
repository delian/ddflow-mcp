"""Regression coverage for B-config-set-leading-brace."""

import pytest

from ddflow.api.setup import config as AS
from ddflow.services import configwrite as CW


@pytest.mark.parametrize(
    ("key", "value", "literal"),
    [
        ("ids.bug", "{prefix}-{seq}", '"{prefix}-{seq}"'),
        ("flow.tag_prefix", "123", '"123"'),
    ],
)
def test_config_set_preserves_string_values(repo, key, value, literal):
    """String knobs keep text even when it spells another TOML type."""
    out = AS.configure(repo, AS.ConfigEdit(set=key, value=value))
    assert out.exit == 0, out.reason
    assert out.data["literal"] == literal

    read = AS.configure(repo, AS.ConfigEdit(filter=key))
    assert read.exit == 0, read.reason
    assert [(row["key"], row["value"]) for row in read.data["rows"]] == [(key, value)]


def test_spelled_malformed_inline_table_falls_back_to_string(repo):
    """The Spelled contract quotes text that only looks like an inline table."""
    res = CW.apply_edit(repo, CW.SetPairs([("flow.tag_prefix", CW.Spelled("{prefix}-{seq}"))]))
    assert res.error == "", res.error

    read = AS.configure(repo, AS.ConfigEdit(filter="flow.tag_prefix"))
    assert read.exit == 0, read.reason
    assert [(row["key"], row["value"]) for row in read.data["rows"]] == [
        ("flow.tag_prefix", "{prefix}-{seq}")
    ]
