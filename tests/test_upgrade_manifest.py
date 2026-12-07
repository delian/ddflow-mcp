"""The shipped upgrade manifest (B-upgrade.2-changes.1-manifest).

The manifest's base plus every release replays to exactly the knobs and event kinds of the
code that ships it. So a knob added, a default flipped or an event kind added without an
entry fails HERE, on the branch that made the change, rather than reaching an operator's
project unannounced (the dedupe warn -> ask flip in 0.1.10 did).
"""

from __future__ import annotations

import importlib.util
import re

import pytest

from ddflow.core.events import version_key
from ddflow.services import upgrade_manifest as UM

# The remedy named in a failure. `scripts/upgrade_manifest.py backfill` is NOT it: it
# rewrites the whole manifest and deletes tracked unreleased fragments on a branch behind main.
FIX = (
    "first sync main into this branch (git merge main), then write one fragment file "
    "ddflow/templates/upgrade/unreleased/<kind>.<key>.toml per change (kind knob_added, "
    "knob_changed, knob_removed or event_added; see docs/guide/upgrading.md); do not run "
    "`scripts/upgrade_manifest.py backfill` on a branch behind main"
)


def test_replaying_the_manifest_gives_this_releases_knobs_and_event_kinds():
    knobs, kinds = UM.replay(UM.load())
    here = UM.knob_defaults()
    missing = sorted(k for k in here if k not in knobs)
    changed = sorted(k for k in here if k in knobs and knobs[k] != here[k])
    gone = sorted(k for k in knobs if k not in here)
    assert not (missing or changed or gone), (
        f"config knobs the upgrade manifest does not announce -- added: {missing}, "
        f"default changed: {changed}, removed: {gone}. Fix: {FIX}. Commit "
        f"ddflow/templates/upgrade/ (one fragment per change under unreleased/); add a "
        f"`why` and, for a changed default, the `effect` a project will see."
    )
    new_kinds, lost = sorted(UM.event_kinds() - kinds), sorted(kinds - UM.event_kinds())
    assert not (new_kinds or lost), (
        f"event kinds the upgrade manifest does not announce -- added: {new_kinds}, "
        f"removed: {lost}. Fix: {FIX}. Commit ddflow/templates/upgrade/."
    )


def test_the_failure_hint_never_recommends_the_destructive_backfill(monkeypatch):
    """A stale branch must not be told to run `backfill`: it deletes tracked fragments.

    Drive the real failure paths (an unannounced knob, an unannounced event kind) and read
    the messages an operator would see.
    """
    here, kinds = UM.knob_defaults(), UM.event_kinds()
    with monkeypatch.context() as m:  # an unannounced knob: the first failure message
        m.setattr(UM, "knob_defaults", lambda: {**here, "zz.fake_knob": 1})
        with pytest.raises(AssertionError) as knob:
            test_replaying_the_manifest_gives_this_releases_knobs_and_event_kinds()
    with monkeypatch.context() as m:  # an unannounced event kind: the second
        m.setattr(UM, "event_kinds", lambda: kinds | {"zz.fake"})
        with pytest.raises(AssertionError) as kind:
            test_replaying_the_manifest_gives_this_releases_knobs_and_event_kinds()
    for msg in (str(knob.value), str(kind.value)):
        assert "git merge main" in msg and "unreleased/" in msg, msg
        assert "knob_added" in msg and "fragment" in msg, msg  # the safe remedy itself
        # every mention of `backfill` must be the prohibition itself, never advice to run it
        assert "do not run" in msg.lower(), msg
        stripped = re.sub(
            r"do not run `[^`]*backfill`", "", msg, flags=re.IGNORECASE
        )
        assert not re.search("backfill", stripped, flags=re.IGNORECASE), stripped


def test_unreleased_fragments_store_defaults_json_encoded():
    """Bff1f5169b0: a `new` default is a JSON-encoded string, whatever its type. The
    SW-remote-config fragments stored bare TOML natives (an int, a list, an unquoted
    string), so `load()` raised ManifestError and `test_installed_adopt_works_end_to_end`
    reddened in the ci. Re-baring one must fail HERE."""
    m = UM.load()  # ManifestError when any fragment's default is not JSON-encoded
    swarm = {
        c.key: c.new for _v, _d, cs in m.releases for c in cs if c.key.startswith("swarm.remote")
    }
    assert swarm["swarm.remote_branch_prefix"] == "swarm/remote/"
    assert swarm["swarm.remote_exclude"] == [".ddflow", ".env", "**/.env"]
    assert swarm["swarm.remote_ssh_argv"] == ["ssh"]
    assert swarm["swarm.remote_bundle_max_bytes"] == 104857600


def test_every_knob_entry_says_why_and_every_changed_default_its_effect():
    changes = UM.load().changes()
    cut = [
        f"{c.version} {c.key}: {c.why}"
        for c in changes
        if re.search(r"\b(e\.g|i\.e)\.$", c.why)
        or c.why.count("(") != c.why.count(")")
        or c.why.rstrip().endswith("...")
    ]
    assert not cut, f"a why cut mid-sentence: {cut}"
    blank = [
        f"{c.version} {c.kind} {c.key}: " + ("effect" if c.why else "why")
        for c in changes
        if c.kind.startswith("knob_") and (not c.why or (c.kind == "knob_changed" and not c.effect))
    ]
    assert not blank, (
        f"upgrade manifest entries a project cannot act on: {blank}. Write the `why` (one "
        f"line) and, for a changed default, the `effect` a project that never set the knob "
        f"will see, in ddflow/templates/upgrade/."
    )


def _script():
    spec = importlib.util.spec_from_file_location(
        "um_script", UM.MANIFEST.parents[3] / "scripts" / "upgrade_manifest.py"
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def test_a_cut_version_takes_over_the_unreleased_entries():
    """Each fragment goes to the release whose commit first holds its file, with its
    hand-written fields; one no release holds stays unreleased (roborev, critic)."""
    script = _script()
    flip = {"kind": "knob_changed", "key": "x.y", "effect": "e", "impact": "breaking"}
    feature = {"kind": "feature", "key": "f"}
    later = {"kind": "knob_added", "key": "z", "why": "hand-written"}
    mine = {
        "by_key": {("knob_changed", "x.y"): flip, ("knob_added", "z"): later},
        "manual": [feature],
    }
    kept = {"0.2.0": {"by_key": {}, "manual": []}, UM.UNRELEASED: mine}
    holds = {("0.2.2", "knob_changed.x.y.toml"), ("0.2.2", "feature.f.toml")}
    two = script.assign_unreleased(kept, ["0.2.0", "0.2.1", "0.2.2"], lambda v, n: (v, n) in holds)
    assert two["0.2.2"] == {"by_key": {("knob_changed", "x.y"): flip}, "manual": [feature]}
    assert "0.2.1" not in two
    assert two[UM.UNRELEASED] == {"by_key": {("knob_added", "z"): later}, "manual": []}
    assert script.assign_unreleased(kept, ["0.2.0"], lambda v, n: True)[UM.UNRELEASED] == mine
    a = {"knobs": {"x.y": 1}, "event_kinds": [], "docs": {}}
    b = {"knobs": {"x.y": 2}, "event_kinds": [], "docs": {"x.y": "Doc."}}
    (e,) = script.diff("0.2.2", a, b, two["0.2.2"]["by_key"])
    assert (e["effect"], e["impact"]) == ("e", "breaking")


def test_holds_asks_git_and_never_reads_could_not_tell_as_absent():
    script = _script()
    assert script.holds("HEAD", "ddflow/templates/upgrade/changes.toml")
    assert not script.holds("HEAD", "ddflow/templates/upgrade/unreleased/no-such.toml")
    with pytest.raises(SystemExit, match="git cannot list"):
        script.holds("0" * 40, "ddflow/templates/upgrade/changes.toml")


def test_the_why_is_the_docs_first_sentence_even_with_an_abbreviation():
    doc = "Files bumped, as a regex (e.g. `0.1.2`). The rest."
    assert _script()._why(doc) == "Files bumped, as a regex (e.g. `0.1.2`)."


def test_changes_since_the_base_name_every_knob_that_differs_from_it():
    m = UM.load()
    here = UM.knob_defaults()
    differs = {k for k, v in here.items() if m.base_knobs.get(k, object()) != v}
    named = {c.key for c in UM.changes_since(m.base_version, m) if c.kind.startswith("knob_")}
    assert differs <= named
    assert len(differs) >= 60  # measured 0.1.3 -> 0.2.0: 63 added, 7 defaults changed


def test_changes_since_a_version_are_the_newer_releases_oldest_first():
    m = UM.load()
    since = UM.changes_since("0.1.9", m)
    assert all(UM.release_key(c.version) > UM.release_key("0.1.9") for c in since)
    versions = [c.version for c in since]
    assert versions == sorted(versions, key=UM.release_key)
    flip = [c for c in since if c.key == "dedupe.on_match"]
    assert [(c.version, c.old, c.new) for c in flip] == [("0.1.10", "warn", "ask")]
    assert "refused" in flip[0].effect
    assert UM.changes_since("not a version", m) == m.changes()
    released = [v for v, _d, _c in m.releases if v != UM.UNRELEASED]
    assert all(c.version == UM.UNRELEASED for c in UM.changes_since(released[-1], m))


def test_every_release_is_listed_oldest_first_after_the_base():
    m = UM.load()
    assert m.base_version == "0.1.3"
    keys = [UM.release_key(v) for v, _d, _c in m.releases]
    assert keys == sorted(keys) and keys[0] > UM.release_key(m.base_version)
    assert all(version_key(v) for v, _d, _c in m.releases if v != UM.UNRELEASED)


BASE = """schema_version = 1
[base]
version = "0.1.0"
event_kinds = ["a.b"]
[base.knobs]
"x.y" = '"old"'
"""


def test_a_fragment_is_an_unreleased_change_and_replays():
    rel = BASE + '[[release]]\nversion = "0.1.1"\n'
    frag = '[[change]]\nkind = "knob_changed"\nkey = "x.y"\nold = \'"old"\'\nnew = \'"new"\'\n'
    kind = '[[change]]\nkind = "event_kind_added"\nkey = "c.d"\n'
    m = UM.parse(rel, [("knob.x.y.toml", frag), ("kind.c.d.toml", kind)])
    assert [v for v, _d, _c in m.releases] == ["0.1.1", UM.UNRELEASED]
    assert UM.replay(m) == ({"x.y": "new"}, {"a.b", "c.d"})
    assert UM.replay(m, upto="0.1.1") == ({"x.y": "old"}, {"a.b"})
    assert [c.key for c in UM.changes_since("0.1.1", m)] == ["c.d", "x.y"]


def test_every_unreleased_fragment_loads_cleanly():
    """Each unreleased fragment is linted at test time, one `UM.parse` per file, so a
    fragment whose `new` (or `old`) is not JSON fails HERE, on the branch that wrote it,
    instead of a `ddflow upgrade` meeting it unannounced (B4b6bbf2400: a knob_added
    fragment with `new = "core"` broke every upgrade command, and the failure was only
    re-recorded into the pinned setup-ops transcript, so the suite stayed green)."""
    broken = []
    for frag in sorted((UM.MANIFEST.parent / UM.FRAGMENTS).glob("*.toml")):
        try:
            UM.parse(BASE, [(frag.name, frag.read_text("utf-8"))])
        except UM.ManifestError as exc:
            broken.append(f"{frag.name}: {exc}")
    assert not broken, (
        "unreleased fragments a `ddflow upgrade` cannot read -- fix or remove them "
        f"(ddflow/templates/upgrade/unreleased/): {broken}"
    )


def test_budget_stop_fragment_declares_a_valid_impact():
    """B-budget-stop-fragment-impact: swarm.budget_stop_enabled hand-wrote impact =
    "behavior", not one of the compatibility contract's classes, so `load()` raised
    ManifestError and every upgrade command reddened on main. A knob_added is additive:
    the fragment must load and replay to the code's default with a valid impact."""
    (c,) = [c for c in UM.load().changes() if c.key == "swarm.budget_stop_enabled"]
    assert c.kind == "knob_added"
    assert c.impact == "additive"
    assert c.new is True


def test_a_null_default_round_trips():
    frag = '[[change]]\nkind = "knob_added"\nkey = "x.z"\nnew = \'null\'\n'
    (c,) = UM.parse(BASE, [("f.toml", frag)]).changes()
    assert c.new is None and c.has_new and not c.has_old


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (
            '[[release]]\nversion = "0.1.1"\n[[release.change]]\nkind = "knob_twiddled"\nkey = "x"\n',
            "kind",
        ),
        (
            '[[release]]\nversion = "0.1.1"\n[[release.change]]\nkind = "knob_added"\nkey = "x"\n',
            "new default",
        ),
        (
            '[[release]]\nversion = "0.1.1"\n[[release.change]]\nkind = "knob_removed"\nkey = "x"\n',
            "old default",
        ),
        (
            '[[release]]\nversion = "0.1.1"\n[[release.change]]\nkind = "feature"\nkey = "x"\nimpact = "huge"\n',
            "impact",
        ),
        (
            '[[release]]\nversion = "0.1.1"\n[[release.change]]\nkind = "feature"\nkey = "x"\nwho = "me"\n',
            "unknown field",
        ),
        ('[[release]]\nversion = "0.1.2"\n[[release]]\nversion = "0.1.1"\n', "oldest first"),
        ('[[release]]\nversion = "0.0.9"\n', "oldest first"),
        ('[[release]]\nversion = "0.1.1"\n[[release]]\nversion = "0.1.1"\n', "twice"),
        ('[[release]]\nversion = "soon"\n', "not a release"),
        ('[release]\nversion = "0.1.1"\n', "array of tables"),
        (
            '[[release]]\nversion = "0.1.1"\n[release.change]\nkind = "feature"\nkey = "x"\n',
            "array of tables",
        ),
        (
            '[[release]]\nversion = "0.1.1"\n[[release.change]]\nkind = "knob_added"\nkey = "x"\nnew = "ask"\n',
            "not JSON",
        ),
    ],
)
def test_a_manifest_that_breaks_the_schema_is_refused(body, why):
    with pytest.raises(UM.ManifestError, match=why):
        UM.parse(BASE + body)


def test_a_release_that_is_not_a_table_is_refused():
    with pytest.raises(UM.ManifestError, match="not a table"):
        UM.parse('release = ["0.1.1"]\n' + BASE)
    for bad in ('"x"', '""', "[]", "0", "false"):
        with pytest.raises(UM.ManifestError, match=r"\[base.knobs\] is a table"):
            UM.parse(f'schema_version = 1\n[base]\nversion = "0.1.0"\nknobs = {bad}\n')
    with pytest.raises(UM.ManifestError, match="not a release"):
        UM.parse('schema_version = 1\n[base]\nversion = "main"\n[[release]]\nversion = "0.2.0"\n')
    with pytest.raises(UM.ManifestError, match="not a release"):
        UM.replay(UM.load(), upto="main")
    for bad in ('""', "0", "[1]"):
        with pytest.raises(UM.ManifestError, match="event_kinds"):
            UM.parse(f'schema_version = 1\n[base]\nversion = "0.1.0"\nevent_kinds = {bad}\n')
    with pytest.raises(UM.ManifestError, match="array of tables"):
        UM.parse('release = ""\n' + BASE)


def test_the_manifest_ships_inside_the_package():
    assert UM.MANIFEST.is_file()
    assert UM.MANIFEST.parent.parent.name == "templates"
    assert UM.MANIFEST.parents[2].name == "ddflow"
