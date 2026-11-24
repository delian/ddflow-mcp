"""SJ-when-grammar, the seam: the catalog is the registered facts, a condition compiles from text, from the
declarative table or from the stored `{"expr": ...}`, and `decide` answers fire / skip / unavailable over
`jobfacts` (FakeGit, a hand-built State, an injected `now`). A condition that cannot be decided never fires."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ddflow.adapters.fakes.git import FakeGit
from ddflow.config import Config
from ddflow.core.jobwhen import WhenError
from ddflow.core.model import Bug, Item, State
from ddflow.services import jobfacts as JF
from ddflow.services import jobwhen_grammar as G

NOW = 1_800_000_000.0


@pytest.fixture
def git() -> FakeGit:
    return FakeGit()


def ctx_for(git, *, st=None, main=None, events=None, cfg=None) -> JF.FactCtx:
    return JF.FactCtx(
        repo=git.repo,
        cfg=cfg or Config(),
        st=st or State(),
        now=NOW + 3600,
        git=git,
        events=events or (lambda: []),
        main=main,
    )


def test_the_catalog_is_the_registered_facts_with_their_types_and_argument_types():
    cat = G.catalog()
    assert set(cat) == set(JF.FACTS)
    assert cat["churn_lines"].type == "int"
    assert dict(cat["churn_lines"].args) == {"since": "str", "globs": "list"}
    assert cat["main_red"].type == "bool" and not cat["main_red"].args
    assert cat["idle_for_minutes"].type == "float"


def test_a_condition_compiles_from_text_the_table_and_the_stored_expr_form():
    text = G.compile_when("facts.main_red == false and facts.open_bugs >= 3")
    table = G.compile_when(
        {
            "all": [
                {"fact": "main_red", "op": "==", "value": False},
                {"fact": "open_bugs", "op": ">=", "value": 3},
            ]
        }
    )
    stored = G.compile_when({"expr": "facts.main_red == false and facts.open_bugs >= 3"})
    assert text.ast == table.ast == stored.ast
    assert text.canonical == "facts.main_red == false and facts.open_bugs >= 3"
    assert text.echo() == {
        "canonical": text.canonical,
        "facts": ["main_red", "open_bugs"],
        "nodes": 7,
        "depth": 3,
    }


def test_definition_time_refusals_name_the_position_the_path_and_the_nearest():
    assert G.check("facts.main_red == false") == []
    (line,) = G.check("facts.main_rd == false")
    assert "column 7" in line and "main_red" in line
    (line,) = G.check({"all": [{"fact": "nope", "op": "==", "value": 1}]})
    assert "when.all[0].fact" in line
    (bad_type,) = G.check(42)
    assert "text or a table" in bad_type
    with pytest.raises(WhenError):
        G.compile_when({"expr": 3})


def test_a_condition_over_real_facts_fires_or_skips(git):
    st = State()
    st.items["T1"] = Item(id="T1", kind="task", globs=["a/**"])
    st.bugs["B1"] = Bug(id="B1", item="T1")
    st.bugs["B2"] = Bug(id="B2", item="T1")
    green = SimpleNamespace(state="green", red=False)
    c = G.compile_when("facts.main_red == false and facts.open_bugs >= 2")
    fire = G.decide(c, ctx_for(git, st=st, main=lambda: green))
    assert fire.decision == "fire" and fire.fires and fire.reason == ""
    assert set(fire.facts) == {"main_red", "open_bugs"}
    skip = G.decide(G.compile_when("facts.open_bugs >= 5"), ctx_for(git, st=st))
    assert skip.decision == "skip" and not skip.fires


def test_an_unavailable_fact_makes_the_job_unavailable_and_it_never_fires(git):
    c = G.compile_when("facts.main_red == false")  # no source for main's state
    d = G.decide(c, ctx_for(git))
    assert d.decision == "unavailable" and not d.fires
    assert "main_red" in d.reason and d.facts["main_red"]["available"] is False
    unknown = G.decide(
        G.compile_when('facts.churn_lines(since="deadbeefdeadbeef") > 1'), ctx_for(git)
    )
    assert unknown.decision == "unavailable"
    assert (
        G.decide(G.compile_when("facts.advisories_new > 0"), ctx_for(git)).decision == "unavailable"
    )


def test_a_decided_term_does_not_cost_the_git_calls_of_the_rest(git):
    red = SimpleNamespace(state="red", red=True)
    c = G.compile_when('facts.main_red == false and facts.churn_lines(since="1d") > 100')
    ctx = ctx_for(git, main=lambda: red)
    d = G.decide(c, ctx)
    assert d.decision == "skip" and ctx.git_calls == 0 and set(d.facts) == {"main_red"}
    both = ctx_for(git, main=lambda: SimpleNamespace(state="green", red=False))
    G.decide(c, both)
    assert both.git_calls >= 1  # now the churn term had to be asked


def test_arguments_flow_to_the_facts(git):
    st = State()
    st.items["T1"] = Item(id="T1", kind="task", globs=["ddflow/api/**"])
    st.bugs["B1"] = Bug(id="B1", item="T1")
    c = G.compile_when(
        'facts.open_bugs(globs=["ddflow/**"]) == 1 and facts.open_bugs(globs=["docs/**"]) == 0'
    )
    assert G.decide(c, ctx_for(git, st=st)).decision == "fire"


def test_no_service_code_reads_the_wall_clock():
    import inspect

    src = inspect.getsource(G)
    for banned in ("time.time", "datetime.now", "import time", "eval(", "exec("):
        assert banned not in src
