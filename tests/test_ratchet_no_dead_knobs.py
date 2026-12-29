"""Ratchet: every documented configuration knob must actually be READ by the code.

A knob an operator can set that nothing consumes is a lie in the documentation, and it
is invisible to every other test — the config loads, the value is stored, and nothing
happens. This is the dead-knob class, and it is mechanically detectable, so it ships as
a check rather than as a rule someone has to remember.

Found four dead knobs on first run (`gates.unavailable_is_failure`,
`lessons.max_results`, `lessons.cadence_growth_pct`, `lessons.cadence_min_entries`);
all four were wired up rather than deleted, because each described behaviour that was
genuinely intended.

The allowlist below may only SHRINK.
"""

from __future__ import annotations

import pathlib
import re
import sys
from functools import cache

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from ddflow.config import Config

#: Knobs the NAME-BASED scan cannot see. Each needs a written reason, and the list may
#: only SHRINK — `test_the_allowlist_only_shrinks` fails on a stale entry.
KNOWN_UNREAD: dict[str, str] = {
    # Read by a shell script, not by Python: scripts/ci/pre-push asks `ddflow config --filter
    # log.pre_push_events` (tests/test_events_committed_doors.py drives all three modes).
    "log.pre_push_events": "read by scripts/ci/pre-push through `ddflow config`",
    # Read dynamically: `cli._prompt_overrides` iterates `dataclasses.fields(cfg.prompts)`
    # and pulls every non-empty value, so no source line ever spells `.prompts.<name>`.
    # Verified live by `test_prompt_override_from_config_is_honoured`, which sets each
    # one and asserts the template actually changes — a stronger check than the grep.
    "prompts.review_system": "read dynamically via dataclasses.fields in _prompt_overrides",
    "prompts.review_user": "read dynamically via dataclasses.fields in _prompt_overrides",
    "prompts.review_checklist": "read dynamically via dataclasses.fields in _prompt_overrides",
    "prompts.gate_instruction": "read dynamically via dataclasses.fields in _prompt_overrides",
    "prompts.session_brief_header": "read dynamically via dataclasses.fields in _prompt_overrides",
    "prompts.agent_brief": "read dynamically via dataclasses.fields in overrides_from",
    "prompts.agent_report": "read dynamically via dataclasses.fields in overrides_from",
    # Read dynamically: `secret_shapes.patterns(session, ...)` and the redact engine pull
    # each redaction regex with `getattr(session, name, None)`, so no source line spells
    # `.session.redact_patterns` / `.session.redact_extra`.
    "session.redact_patterns": "read dynamically via getattr(session, name) in core/secret_shapes.py",
    "session.redact_extra": "read dynamically via getattr(session, name) in core/secret_shapes.py",
    # Read dynamically: `seedpack.Knobs.from_config` builds each field from
    # `getattr(cfg.swarm, 'seed_' + field.name)`, so no source line spells `.swarm.seed_<field>`.
    "swarm.seed_max_tokens": "read dynamically via seedpack.Knobs.from_config (getattr(cfg.swarm, 'seed_' + field.name))",
    "swarm.seed_max_decisions": "read dynamically via seedpack.Knobs.from_config (getattr(cfg.swarm, 'seed_' + field.name))",
    "swarm.seed_max_rules": "read dynamically via seedpack.Knobs.from_config (getattr(cfg.swarm, 'seed_' + field.name))",
    "swarm.seed_max_lessons": "read dynamically via seedpack.Knobs.from_config (getattr(cfg.swarm, 'seed_' + field.name))",
    "swarm.seed_entry_chars": "read dynamically via seedpack.Knobs.from_config (getattr(cfg.swarm, 'seed_' + field.name))",
    "swarm.seed_item_chars": "read dynamically via seedpack.Knobs.from_config (getattr(cfg.swarm, 'seed_' + field.name))",
    "swarm.seed_handoff_chars": "read dynamically via seedpack.Knobs.from_config (getattr(cfg.swarm, 'seed_' + field.name))",
    # Declared for the `pins drivers --check` mergiraf evaluation (mergedrivers.keep_mergiraf);
    # that caller is not yet wired, so nothing reads it yet.
    "pins.mergiraf_keep_pct": "declared for the `pins drivers --check` mergiraf keep/drop evaluation; keep_mergiraf has no caller yet",
    # Read through an alias the regex cannot see: `cfg = Config.load(repo).companions` then
    # `cfg.tool_run_timeout_s` (ddflow/services/toolrun.py) IS a read of companions.*.
    "companions.tool_run_timeout_s": "read via alias cfg = Config.load(repo).companions in services/toolrun.py",
    # Declared for TE-limit-aware-routing: read by the section's own accessors
    # (`PricesConfig.limit_of` / `reset_of` read `self.limit` / `self.reset`), so no source
    # line spells `.prices.limit`. `services/limit_routing` has no production caller yet, the
    # same standing as `pins.mergiraf_keep_pct`; `test_the_prices_accessors_read_the_knobs`
    # proves the accessors do read them.
    "prices.limit": "read via PricesConfig.limit_of (self.limit); services/limit_routing has no production caller yet",
    "prices.reset": "read via PricesConfig.reset_of (self.reset); services/limit_routing has no production caller yet",
    # Read via the EtaConfig handed to services/eta/data.build (a parameter the name-based
    # scan cannot see): `build(facts, eta)` reads `eta.window_days` / `eta.min_samples`, and
    # tests/test_eta_data.py proves both are live (test_gate_durations_respect_the_rolling_window,
    # test_figures_under_min_samples_are_withheld_not_zero). data.build has no production caller
    # yet -- the ETA-model / ETA-simulator / ETA-cli items consume the tables after this one.
    "eta.window_days": "read via EtaConfig in services/eta/data.build(); no production caller yet (ETA-model/simulator items follow)",
    "eta.min_samples": "read via EtaConfig in services/eta/data.build(); no production caller yet (ETA-model/simulator items follow)",
    # The R-eta-prediction shipping bar (the item's falsifier), declared here so a stale model
    # is demoted rather than trusted; read by the prediction item (not yet built).
    "eta.coverage_bar": "the R-eta-prediction shipping bar; read by the prediction item (not yet built)",
    # [regen] is declared config-only (RG-classes-config); each knob is read by the item named.
    "regen.conflict_class": "read by RG-sync-class (the merge/sync conflict path); config-only until then",
    "regen.recipe_classes": "read by RG-sync-class (per-recipe override of conflict_class); config-only until then",
    "regen.stale_status": "read by RG-stale-generated-state (status/brief/digest); config-only until then",
    "regen.main_red_exempt": "read by RG-stale-generated-state and RG-main-red-classify; config-only until then",
    "regen.auto_commit": "read by RG-refresh-trigger (the merge-tail refresh); config-only until then",
    "regen.data_only": "read by RG-diff-scope-verify (additions-only guard, operator 2026-11-16); config-only until then",
    "regen.max_regens_per_day": "read by RG-refresh-trigger (daily cap); config-only until then",
    "regen.max_regens_per_sha": "read by RG-refresh-trigger (per-sha cap); config-only until then",
    "regen.max_diff_lines": "read by RG-diff-scope-verify (diff size cap); config-only until then",
    # Read only by tests/test_default_toml.py::test_the_file_stays_under_the_size_limit — the
    # size ratchet IS the check, so the packaged file's bound has no production reader.
    "quality.default_toml_max_bytes": "read by tests/test_default_toml.py (the default.toml size ratchet); no production reader — the test is the check",
}


@cache  # read once for the whole file: two tests scan the live tree, more look at it
def _file_sources() -> tuple[str, ...]:
    pkg = pathlib.Path(__file__).resolve().parents[1] / "ddflow"
    # `rglob`, not `glob`: the package is layered (core/ infra/ services/ views/
    # surfaces/) and a non-recursive scan sees only `__init__.py` and `config.py` —
    # which reports every knob in the package as dead. `test_the_scan_is_not_vacuous`
    # below is what caught that, and is why it exists. One entry per file, because a
    # local alias names a section within that file only (see `_aliases`).
    return tuple(
        p.read_text("utf-8")
        for p in pkg.rglob("*.py")
        # The config's own definitions are not reads: the `config` package (successor of the
        # old `config.py`) and its `config_sections` package. A reader NAMED `config.py`
        # (ddflow/api/setup/config.py reads `[enforce].machine_local_keys`) is a READ, not a
        # definition, so it stays in the scan.
        if p.relative_to(pkg).parts[0] not in ("config", "config_sections")
        and "__pycache__" not in str(p)
    )


def _sources() -> str:
    return "\n".join(_file_sources())


#: A name bound to a config section: `lc = cfg.loops` -> "loops". `(?![\w.])` keeps a
#: deeper path from binding: `agent=cfg.agent.id` must NOT bind "agent", or the scan
#: quietly weakens for every `agent.*` knob.
_ALIAS_RE = re.compile(r"(\w+)\s*=\s*(?:self\.)?(?:[\w]+\.)?cfg\.(\w+)(?![\w.])")


def _aliases(src: str) -> dict[str, str]:
    """Names bound to a config section in ONE file: ``lc = cfg.loops`` -> {"lc": "loops"}.

    Resolving a local name keeps the detector strong. The alternative — allowlisting every
    knob read through an alias — would grow the exemption list for a pattern that is
    perfectly good style, and an exemption list that grows for good reasons stops being
    read for the bad ones.
    """
    return {m.group(1): m.group(2) for m in _ALIAS_RE.finditer(src)}


def _unique_aliases(per_file: list[dict[str, str]]) -> dict[str, str]:
    """Names bound to exactly ONE section across the whole tree.

    A section carried under a name across files — a parameter like ``session`` or an
    attribute like ``log_cfg`` — is read in a file that never binds it to ``cfg.<that
    section>``, so that name is unambiguous and its reads are matched anywhere. A name
    bound to SEVERAL sections (``s = cfg.schedule`` in one file, ``s = cfg.swarm`` in
    another) is a local short name and must resolve per file, so it is omitted here.
    """
    sections: dict[str, set[str]] = {}
    for aliases in per_file:
        for name, sec in aliases.items():
            sections.setdefault(name, set()).add(sec)
    return {name: next(iter(secs)) for name, secs in sections.items() if len(secs) == 1}


#: `owner.name` at every place it is spelled, `a.b.c` as both `a.b` and `b.c`.
_READ_RE = re.compile(r"(?=(?<!\w)(\w+)\.(\w+))")


@cache
def _reads(src: str) -> frozenset[tuple[str, str, bool]]:
    """Every ``owner.name`` that ``src`` spells, and whether ``owner`` is itself read from something
    (`cfg.lease.ttl_s` has ("lease", "ttl_s", True))."""
    return frozenset(
        (m[1], m[2], m.start() > 0 and src[m.start() - 1] == ".") for m in _READ_RE.finditer(src)
    )


def dead_knobs(keys: list[str] | None = None, src: str | list[str] | None = None) -> list[str]:
    """Which of ``keys`` never appear in ``src``.

    Both inputs are injectable so the detector itself can be tested against planted
    input. A scan whose inputs can only come from the live tree is a scan that cannot
    be shown to work — it passes identically when it has silently stopped looking.
    ``src`` is one file's text; pass a list of strings to plant several files.

    What each file reads is collected once and every knob looked up in it: a search of every
    file for every knob took 17 s, in every ci (TS-dead-knob-scan-once).
    """
    files = _file_sources() if src is None else [src] if isinstance(src, str) else src
    keys = [k for k, *_ in Config.load().explain()] if keys is None else keys
    per_file = [_aliases(text) for text in files]
    unique = _unique_aliases(per_file)  # hoisted: rebuilt under the loop it was N times
    read: set[tuple[str, str]] = set()  # (section, knob)
    for text, aliases in zip(files, per_file, strict=True):
        for owner, name, deeper in _reads(text):
            if deeper:
                read.add((owner, name))
            # A local alias is resolved within the file that bound it; a name unambiguous across
            # the tree is matched in any file (`_unique_aliases`).
            for section in {aliases.get(owner), unique.get(owner)} - {None}:
                read.add((section, name))
    deep = [key for key in keys if key.count(".") != 1]
    assert not deep, f"this scan knows `section.knob` only; teach it these: {deep}"
    return [key for key in keys if tuple(key.split(".")) not in read]


def test_no_knob_is_dead():
    dead = [k for k in dead_knobs() if k not in KNOWN_UNREAD]
    assert not dead, (
        f"these knobs are documented but never read — either wire them up or delete them: {dead}"
    )


def test_the_allowlist_only_shrinks():
    dead = dead_knobs()  # computed once: the list comprehension ran the scan per entry
    stale = [k for k in KNOWN_UNREAD if k not in dead]
    assert not stale, f"allowlisted knobs that are now read; remove them: {stale}"


def test_the_merge_knob_require_gates_is_read():
    """`[merge].require_gates` is consumed as `cfg.merge.require_gates`
    (merge_force.mode_of), not a bare `getattr` the name-based scan cannot see."""
    assert dead_knobs(["merge.require_gates"]) == []


def test_the_perf_detect_knobs_are_read():
    """`[perf_metrics].detect_*` are consumed by ``core/perfdetect.py`` through a
    ``PerfMetricsConfig`` it is handed (``cfg.detect_*``), which the name scan cannot
    see; ``_section_knobs`` spells each as ``.perf_metrics.detect_*`` (bug B61962d45e0)."""
    assert (
        dead_knobs(
            [
                "perf_metrics.detect_min_samples",
                "perf_metrics.detect_relative_threshold",
                "perf_metrics.detect_absolute_floor_s",
                "perf_metrics.detect_persistence_windows",
                "perf_metrics.detect_creep_alpha",
                "perf_metrics.detect_creep_threshold",
            ]
        )
        == []
    )


def test_the_detector_resolves_section_aliases():
    """`lc = cfg.loops` then `lc.max_gate_flaps` is a read, and must not be reported."""
    src = "lc = cfg.loops\nif flips < lc.max_gate_flaps: pass"
    assert dead_knobs(["loops.max_gate_flaps"], src) == []
    assert dead_knobs(["loops.max_reopens"], src) == ["loops.max_reopens"]


def test_the_alias_map_is_scoped_to_one_file():
    """A local alias lives in ONE file, so `s = cfg.swarm` elsewhere must not steal `s`
    from `s = cfg.schedule` and hide the schedule.* reads behind the swarm binding."""
    src = [
        "s = cfg.schedule\nif age > s.max_age_s: pass\n",
        "s = cfg.swarm\nif w > s.window_s: pass\n",
    ]
    assert dead_knobs(["schedule.max_age_s", "swarm.window_s"], src) == []


def test_the_detector_can_still_see():
    """Planted-bad-input checks: a detector that cannot fail is not a detector."""
    # A knob that is definitely absent must be reported...
    assert dead_knobs(["lease.definitely_unreferenced_xyzzy"], "nothing here") == [
        "lease.definitely_unreferenced_xyzzy"
    ]
    # ...and one that is present must not be.
    assert dead_knobs(["lease.ttl_s"], "x = cfg.lease.ttl_s") == []


def test_a_name_the_scan_does_not_know_is_refused_not_called_dead():
    with pytest.raises(AssertionError, match=r"lease\.limits\.min_ttl"):
        dead_knobs(["lease.limits.min_ttl"], "cfg.lease.limits.min_ttl")


def test_the_alias_map_is_built_once_not_once_per_key(monkeypatch):
    """`_unique_aliases(per_file)` sat inside the `for key` loop: a scan over N knobs
    rebuilt the whole-tree alias map N times. Hoisted out, the map is built once,
    whatever the key count. Pre-fix this loop built it once per key."""
    calls: list[int] = []
    real = _unique_aliases

    def counted(per_file):
        calls.append(1)
        return real(per_file)

    monkeypatch.setattr(sys.modules[__name__], "_unique_aliases", counted)
    # Three keys force three loop iterations; pre-fix each one rebuilt the map.
    dead_knobs(["ui.warp", "ui.zorch", "ui.plugh"], "u = cfg.ui\n")
    assert calls == [1]


def test_the_scan_is_not_vacuous():
    """Positive harvest: the real enumeration must actually find knobs to check."""
    keys = [k for k, *_ in Config.load().explain()]
    assert len(keys) > 20, f"only {len(keys)} knobs enumerated; did the scan break?"
    assert _sources().count("cfg.") > 20, "the source scan returned almost nothing"


#: A selected `ddflow ci run` runs this file for EVERY item (B7d4ab0b268): its input is the whole
#: code base, so no import closure can know a change breaks it.
ALWAYS = True


def test_the_prices_accessors_read_the_knobs():
    """The `KNOWN_UNREAD` reason for `prices.limit` / `prices.reset`: the accessors really read
    them -- per model, so a constant return cannot pass -- and an exemption cannot outlive the
    read."""
    cfg = Config()
    cfg.prices.limit = {"a": "5", "b": 7}
    cfg.prices.reset = {"a": "1d", "b": "2d"}
    assert (cfg.prices.limit_of("a"), cfg.prices.limit_of("b")) == (5.0, 7.0)
    assert cfg.prices.limit_of("other") is None
    assert (cfg.prices.reset_of("a"), cfg.prices.reset_of("b")) == ("1d", "2d")
    assert cfg.prices.reset_of("other") == "1mo"
    cfg.prices.limit = {"a": 9, "c": "2.5"}  # a second map: only a live read follows it
    cfg.prices.reset = {"c": "1w"}
    assert (cfg.prices.limit_of("a"), cfg.prices.limit_of("c")) == (9.0, 2.5)
    assert cfg.prices.limit_of("b") is None
    assert (cfg.prices.reset_of("c"), cfg.prices.reset_of("a")) == ("1w", "1mo")
