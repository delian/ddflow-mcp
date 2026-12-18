"""Source scans taken out of test files too dear to run for every item (Bc2e84ec92f). Each reads
a whole package (or subtree) as text, which no import closure reaches, so a selected ci ran none of
them and a violation landed. This module is cheap and always runs; add such a scan here, or declare
`ALWAYS = True` on a cheap file (`test_ci_always_guards.py` fails when a scan does neither)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from estimator_guard import _planning_estimate_references

ALWAYS = True  # scans the whole package source: no import closure reaches it (Bc2e84ec92f)

ROOT = Path(__file__).resolve().parents[1]


def _spoken(sources) -> set[str]:
    """The string literals of ``sources`` that are not a dict KEY, so the registry and the
    history verbs do not count. A read (`ev.kind == "x"`) still does: this proves a kind is
    spoken outside its tables, not that a command emits it (Bb68a3d5496 holds that)."""
    said: set[str] = set()
    for source in sources:
        nodes = list(ast.walk(ast.parse(source)))
        keys = {id(k) for n in nodes if isinstance(n, ast.Dict) for k in n.keys}
        said |= {
            n.value
            for n in nodes
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in keys
        }
    return said


#: kinds that are declared and that nothing emits, each with why it may stay
_UNEMITTED = {
    "reviewer.approved": "legacy: read from old logs, replaced by `approval.granted`",
    "bug.reported_upstream": "no emitter: open bug B128a101465",
}


def test_every_declared_event_kind_can_actually_be_emitted():
    """A vocabulary with no way to say the words.

    `item.abandoned`, `task.removed` and `phase.removed` were declared in the handler
    registry and handled by the fold, and no command emitted any of them — so three
    legitimate states of a work item were unreachable.

    A kind goes on `_UNEMITTED` only with a reason that survives being read aloud a year
    later; "we might implement it" was not one (B6, which removed `log.compacted`).
    """
    from ddflow.core.model import HANDLERS

    said = _spoken(f.read_text("utf-8") for f in (ROOT / "ddflow").rglob("*.py"))
    dead = {k for k in HANDLERS if not k.startswith("gate.") and k not in said}
    assert dead == set(_UNEMITTED), f"event kinds nothing can emit: {sorted(dead)}"


def _bound_names(tree) -> tuple[set[str], set[str]]:
    """(names bound to the worktree module, names bound to its `remove`) in one module."""

    modules: set[str] = set()
    funcs: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            mod = n.module or ""
            for a in n.names:
                if mod.endswith("infra") and a.name == "worktree":
                    modules.add(a.asname or a.name)
                elif mod.endswith("infra.worktree") and a.name == "remove":
                    funcs.add(a.asname or a.name)
        elif isinstance(n, ast.Import):
            modules |= {a.asname or a.name for a in n.names if a.name.endswith("infra.worktree")}
    return modules, funcs


def _calls_remove(tree, modules: set[str], funcs: set[str]) -> bool:

    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr == "remove" and ast.unparse(f.value) in modules:
            return True
        if isinstance(f, ast.Name) and f.id in funcs:
            return True
    return False


def _removal_callers(root: Path) -> list[str]:
    """The modules that CALL `infra.worktree.remove`, under whatever name they bound it:
    the module under an alias (`W`, `worktree`, ...) or the function imported by name."""

    found = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "worktree.py":
            continue
        tree = ast.parse(path.read_text("utf-8"))
        if _calls_remove(tree, *_bound_names(tree)):
            found.append(path.relative_to(root).as_posix())
    return found


def test_nothing_but_dispose_removes_a_worktree():
    """Merge, the PR flow, cleanup and onboarding all end in `cleanup.dispose_tree`; a new
    caller of `worktree.remove` would be an unguarded, unlogged fifth path."""
    root = Path(__file__).resolve().parents[1] / "ddflow"
    assert _removal_callers(root) == ["services/cleanup/dispose.py"]


def test_the_removal_scan_sees_every_way_to_call_it(tmp_path):
    (tmp_path / "a.py").write_text("from ..infra import worktree as X\nX.remove(1)\n")
    (tmp_path / "b.py").write_text("from ..infra.worktree import remove as rm\nrm(1)\n")
    (tmp_path / "c.py").write_text("from ..infra.worktree import remove\nremove(1)\n")
    (tmp_path / "d.py").write_text("import ddflow.infra.worktree as w\nw.remove(1)\n")
    (tmp_path / "e.py").write_text("from ..infra import worktree as W\nW.list_worktrees(1)\n")
    (tmp_path / "f.py").write_text("items = []\nitems.remove(1)\n")
    assert _removal_callers(tmp_path) == ["a.py", "b.py", "c.py", "d.py"]


def test_no_ddflow_code_but_the_log_writes_a_shard():
    """The mark is only a safe alarm if ddflow itself never shrinks a shard: every writer
    outside infra/log.py that names an events shard must only read it."""
    root = Path(__file__).resolve().parents[1] / "ddflow"
    writers = ("write_text", "write_bytes", "unlink", "truncate", "atomic_write", "os.replace")
    skip = {"infra/log.py", "services/shardmarks.py"}
    offenders = []
    for p in root.rglob("*.py"):
        rel = p.relative_to(root).as_posix()
        if rel in skip:
            continue
        for n, line in enumerate(p.read_text("utf-8").splitlines(), 1):
            if (".jsonl" in line or "events_dir" in line) and any(w in line for w in writers):
                offenders.append(f"{rel}:{n}: {line.strip()}")
    assert not offenders, offenders


def test_no_mcp_tool_carries_the_approvals_verbs():
    root = Path(__file__).resolve().parents[1]
    # nothing the MCP server reaches imports the module that answers, and no tool is named for it
    mcp_side = [root / "ddflow/surfaces/mcp.py", *(root / "ddflow/surfaces/tools").rglob("*.py")]
    for p in mcp_side:
        if p.exists():
            text = p.read_text("utf-8")
            assert "approvals_answer" not in text and "ddflow_approvals" not in text, p
    from ddflow.surfaces.declared import approvals as D

    # CLI-only but for the three ddflow_session actions RA-mcp adds (ask, asks, withdraw):
    # no tool answers, and every answer verb stays tool-less
    assert D.COMMANDS
    carried = {c.tool for c in D.COMMANDS if c.tool}
    assert carried == {"ddflow_session_ask", "ddflow_session_asks", "ddflow_session_withdraw"}
    assert all(c.tool == "" for c in D.COMMANDS if c.path[:1] == ("approvals",))
    tools = {c.tool for mod in _declared_modules() for c in mod.COMMANDS if c.tool}
    assert not [t for t in tools if "approvals" in t]


def _declared_modules():
    import importlib
    import pkgutil

    import ddflow.surfaces.declared as pkg

    for info in pkgutil.iter_modules(pkg.__path__):
        mod = importlib.import_module(f"{pkg.__name__}.{info.name}")
        if hasattr(mod, "COMMANDS"):
            yield mod


def test_gates_and_fasttrack_never_consume_the_planning_estimate():
    root = Path(__file__).resolve().parents[1] / "ddflow"
    paths = [
        *(root / "api" / "gates").rglob("*.py"),
        *(root / "api" / "review").rglob("*.py"),
        *(root / "services" / "gates").rglob("*.py"),
        root / "services" / "metrics" / "tiny.py",
    ]
    assert len(paths) > 10
    for path in paths:
        package = ".".join(path.parent.relative_to(root.parent).parts)
        module = package if path.stem == "__init__" else f"{package}.{path.stem}"
        references = _planning_estimate_references(
            path.read_text(encoding="utf-8"), package=package, module=module
        )
        assert not references, (path, references)


#: What is left of the old rule- and decision-specific stacks, by module: nothing of these.
_FORBIDDEN = {
    "ddflow/services/rules.py": (
        "fnmatch",
        "textsim",
        "_globs_match",
        "_tokenize",
        "matches_globs",
    ),
    "ddflow/api/rules": ("fnmatch", "textsim", "_get_overlap_terms", "_tokenize", "_compared"),
    "ddflow/api/decisions.py": ("conflicts",),
    "ddflow/api/lifecycle/brief.py": ("conflicts",),
}


@pytest.mark.parametrize("path", sorted(_FORBIDDEN))
def test_no_rule_or_decision_specific_matcher_or_tokenizer_remains(path) -> None:
    # `ddflow/api/rules` is a package: the forbidden names must stay out of every
    # submodule, not just the (former) single file.
    target = ROOT / path
    sources = sorted(target.rglob("*.py")) if target.is_dir() else [target]
    for source in sources:
        text = source.read_text("utf-8")
        left = [w for w in _FORBIDDEN[path] if re.search(rf"\b{re.escape(w)}\b", text)]
        assert not left, (path, left)


def test_no_module_spells_a_bookkeeping_pathspec_itself():
    root = Path(__file__).resolve().parent.parent / "ddflow"
    spelled = [
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if p.name != "bookkeeping.py" and "(exclude).ddflow" in p.read_text("utf-8")
    ]
    assert spelled == []


def test_only_services_identity_defines_or_reads_the_agent_marker():
    """A private copy of the rule drifts: the harness variable, the function name and the
    marker table each appear only in services/identity (and its two re-exports)."""
    root = Path(__file__).resolve().parents[1] / "ddflow"
    reexports = {"services/approval.py", "services/reviewer_trust.py"}
    for token, allowed in (
        # `config_sections/bugs.py` names the variable only as a pattern in `[bugs].repro_env`,
        # the list of variables a reproduction bundle RECORDS (B6307b787dd): data about the
        # environment, not a read of the agent marker, so it is no second copy of the rule.
        ("CLAUDECODE", {"services/identity.py", "config_sections/bugs.py"}),
        ("def agent_marker", {"services/identity.py"}),
        ("HARNESS_MARKERS", {"services/identity.py"} | reexports),
    ):
        homes = {
            p.relative_to(root).as_posix()
            for p in root.rglob("*.py")
            if token in p.read_text("utf-8")
        }
        assert homes <= allowed, (token, homes - allowed)


def test_every_entry_of_the_timeout_table_has_a_reader():
    """An entry nothing reads is a number that changes nothing when edited."""
    from ddflow.infra import proc as P

    src = "\n".join(p.read_text("utf-8") for p in Path(P.__file__).parents[1].rglob("*.py"))
    dead = [
        k for k in P.TIMEOUTS if f'TIMEOUTS["{k}"]' not in src.replace("P.TIMEOUTS", "TIMEOUTS")
    ]
    assert not dead, f"TIMEOUTS entries nothing reads: {dead}"


def test_a_declaration_is_not_an_emission():
    """Bb68a3d5496: the registry's own keys satisfied the scan, so no kind was ever dead."""
    registry = 'HANDLERS = {"item.never": h, "item.sent": h}\n'
    emitter = 'log.append("item.sent", i)\n'
    assert _spoken([registry, emitter]) >= {"item.sent"}
    assert "item.never" not in _spoken([registry, emitter])
