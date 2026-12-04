"""Planning estimates use one deterministic calibration or an explicit filer value."""

import ast
import json
import re
from collections import Counter, deque
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from helpers import git

from ddflow.core import clock, complexity
from ddflow.core.complexity import (
    CALIBRATION,
    Backtest,
    Estimate,
    backtest,
    bucket,
    estimate,
    valid_lines,
)
from ddflow.core.events import Event
from ddflow.core.model import State
from ddflow.core.records.items import Item
from ddflow.infra.log import EventLog
from ddflow.services.metrics import estimate as estimate_view
from ddflow.services.metrics.lockgit import GitProbes


def test_filer_estimate_uses_the_common_size_bands():
    item = Item("EXAMPLE", "task", title="Add a metrics view")

    assert estimate(item, filer_lines=50) == Estimate(50, "XS", "filer")
    assert estimate(item, filer_lines=51) == Estimate(51, "S", "filer")
    assert estimate(item, filer_lines=1_001) == Estimate(1_001, "XL", "filer")
    assert not valid_lines(True) and not valid_lines(0) and not valid_lines("150")


def test_calibration_is_deterministic_for_an_existing_task():
    item = Item(
        "EXAMPLE",
        "task",
        title="Add a metrics view",
        body="Acceptance needs the view and a test.",
        globs=["views/*.py", "tests/test_views.py"],
        needs=["BASE"],
    )

    first = estimate(item)
    item.globs.reverse()
    assert estimate(item) == first
    assert first.lines > 0 and first.source == "calibrated"
    assert first.calibration == CALIBRATION
    assert [bucket(lines) for lines in (50, 150, 400, 1_000, 1_001)] == [0, 1, 2, 3, 4]


def test_filer_estimate_is_recorded_and_visible(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "PLAN", "--title", "Plan a delivery", "--estimate-lines", "67"
    )
    assert code == 0, out + err

    events = [event for event in EventLog(repo).read_all() if event.subject == "PLAN"]
    added = next(event for event in events if event.kind == "task.added")
    assert added.data["estimate_lines"] == 67
    expected = {"lines": 67, "size": "S", "source": "filer", "calibration": ""}

    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    shown = json.loads(out)
    assert shown["complexity_estimate"] == expected
    code, out, err = run_cli(repo, "--json", "list", "task")
    assert code == 0, out + err
    assert json.loads(out)["rows"][0]["complexity_estimate"] == expected
    code, out, err = run_cli(repo, "brief", "--item", "PLAN")
    assert code == 0, out + err
    assert "Planning estimate 67 changed lines (S, filer)" in out


def test_rename_preserves_the_filer_estimate(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "PLAN", "--title", "Plan a delivery", "--estimate-lines", "67"
    )
    assert code == 0, out + err
    code, out, err = run_cli(
        repo, "config", "--set", "metrics.estimate_model", "{ enabled = false }"
    )
    assert code == 0, out + err

    code, out, err = run_cli(repo, "rename", "PLAN", "MOVED")
    assert code == 0, out + err

    added = next(
        event
        for event in EventLog(repo).read_all()
        if event.kind == "task.added" and event.subject == "MOVED"
    )
    assert added.data.get("estimate_lines") == 67
    code, out, err = run_cli(repo, "--json", "show", "MOVED")
    assert code == 0, out + err
    assert json.loads(out)["complexity_estimate"] == {
        "lines": 67,
        "size": "S",
        "source": "filer",
        "calibration": "",
    }


def test_project_planning_model_changes_the_shared_read_views(repo):
    assert run_cli(repo, "init")[0] == 0
    config = (
        '{ cutoff = "2026-11-01", intercept = 2.0, margin = 1.0, '
        "size_limits = [1, 5, 20, 100], weights = {}, title_terms = {}, body_terms = {} }"
    )
    code, out, err = run_cli(repo, "config", "--set", "metrics.estimate_model", config)
    assert code == 0, out + err
    assert run_cli(repo, "task", "add", "PLAN", "--title", "A task")[0] == 0

    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    expected = {
        "lines": 6,
        "size": "M",
        "source": "calibrated",
        "calibration": "2026-11-01",
    }
    assert json.loads(out)["complexity_estimate"] == expected
    code, out, err = run_cli(repo, "--json", "list", "task")
    assert code == 0, out + err
    assert json.loads(out)["rows"][0]["complexity_estimate"] == expected
    code, out, err = run_cli(repo, "brief", "--item", "PLAN")
    assert code == 0, out + err
    assert "Planning estimate 6 changed lines (M, calibrated)" in out
    code, out, err = run_cli(repo, "claim", "PLAN", "--no-worktree")
    assert code == 0, out + err
    acquired = next(event for event in EventLog(repo).read_all() if event.kind == "lease.acquired")
    assert acquired.data["complexity_estimate"] == expected


def test_project_can_turn_off_automatic_estimates_and_keep_filer_values(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "config", "--set", "metrics.estimate_model", "{ enabled = false }"
    )
    assert code == 0, out + err
    assert run_cli(repo, "task", "add", "AUTO", "--title", "Automatic planning")[0] == 0
    assert (
        run_cli(repo, "task", "add", "FILED", "--title", "Filed", "--estimate-lines", "30")[0] == 0
    )
    code, out, err = run_cli(repo, "--json", "list", "task")
    assert code == 0, out + err
    planning = {row["id"]: row.get("complexity_estimate") for row in json.loads(out)["rows"]}
    assert planning["AUTO"] is None
    assert planning["FILED"]["lines"] == 30 and planning["FILED"]["source"] == "filer"
    code, out, err = run_cli(repo, "brief", "--item", "AUTO")
    assert code == 0, out + err
    assert "Planning estimate" not in out
    for item in ("AUTO", "FILED"):
        code, out, err = run_cli(repo, "claim", item, "--no-worktree")
        assert code == 0, out + err
        code, out, err = run_cli(repo, "release", item)
        assert code == 0, out + err
    acquired = {
        event.subject: event.data
        for event in EventLog(repo).read_all()
        if event.kind == "lease.acquired"
    }
    assert "complexity_estimate" not in acquired["AUTO"]
    assert acquired["FILED"]["complexity_estimate"] == {
        "lines": 30,
        "size": "XS",
        "source": "filer",
        "calibration": "",
    }


def test_project_rejects_invalid_size_boundaries(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "config", "--set", "metrics.estimate_model", "{ size_limits = [1, 5, 5, 10] }"
    )
    assert code != 0
    assert "invalid planning model setting 'size_limits'" in out + err


def test_nonpositive_filer_estimate_is_refused(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "PLAN", "--title", "Plan a delivery", "--estimate-lines", "0"
    )

    assert code != 0
    assert "positive integer" in (out + err)
    assert not [e for e in EventLog(repo).read_all() if e.kind == "task.added"]


def test_claim_records_the_estimate_on_the_lease(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "PLAN", "--title", "Plan a delivery", "--estimate-lines", "67"
    )
    assert code == 0, out + err
    code, out, err = run_cli(repo, "claim", "PLAN")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "heartbeat", "PLAN")
    assert code == 0, out + err

    expected = {"lines": 67, "size": "S", "source": "filer", "calibration": ""}
    events = [event for event in EventLog(repo).read_all() if event.subject == "PLAN"]
    acquired = [event for event in events if event.kind == "lease.acquired"]
    assert len(acquired) == 1
    assert acquired[0].data["complexity_estimate"] == expected
    assert any(event.kind == "lease.renewed" for event in events)
    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    assert json.loads(out)["lease"]["complexity_estimate"] == expected


def test_claim_calibrates_its_scope_and_keeps_that_snapshot(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(repo, "task", "add", "PLAN", "--title", "Plan a delivery")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "claim", "PLAN", "--globs", "docs/delivery.md")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    shown = json.loads(out)
    planned = shown["complexity_estimate"]
    assert planned["source"] == "calibrated"
    assert shown["lease"]["complexity_estimate"] == planned

    code, out, err = run_cli(repo, "claim", "PLAN", "--globs", "ddflow/services/*.py")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    renewed = json.loads(out)
    assert renewed["complexity_estimate"] != planned
    assert renewed["lease"]["complexity_estimate"] == planned


def test_backtest_uses_average_ranks_for_ties_and_preserves_unknowns():
    assert backtest([]) == Backtest(0)
    assert backtest([(800, 1_200)]) == Backtest(1, within_one=1.0)
    tied = backtest([(50, 40), (50, 100), (800, 1_200)])
    assert tied.rank_correlation == pytest.approx(0.8660254)
    assert tied.within_one == 1.0 and tied.small_samples == 2 and tied.small_over_400 == 0.0
    risky = backtest([(150, 401), (300, 440)])
    assert risky.within_one == 0.5 and risky.small_over_400 == 1.0


def test_backtest_uses_project_bands_and_keeps_the_published_400_line_benchmark():
    pairs = [(1, 21), (10, 401)]
    model = complexity.configured_model({"size_limits": [1, 5, 20, 100]})
    defaults = backtest(pairs)
    custom = backtest(pairs, model)
    assert defaults.within_one == 0.5
    assert custom.within_one == 0.0
    assert custom.small_samples == defaults.small_samples == 2
    assert custom.small_over_400 == defaults.small_over_400 == 0.5


@pytest.mark.parametrize("landed", [0, 450])
def test_estimate_metrics_compare_completed_landings_outside_calibration(landed):
    events = [
        Event(kind="task.added", subject="EARLY", ts="2026-11-05T00:00:00Z"),
        Event(
            kind="task.added",
            subject="MEASURED",
            ts="2026-11-06T00:00:00Z",
            data={"estimate_lines": 100},
        ),
        Event(kind="task.added", subject="NO-GIT", ts="2026-11-07T00:00:00Z"),
        Event(
            kind="worktree.merged",
            subject="MEASURED",
            ts="2026-11-09T00:00:00Z",
            data={"landed_before": "aaa1111", "landed_after": "bbb2222"},
        ),
        Event(kind="item.completed", subject="EARLY", ts="2026-11-10T00:00:00Z"),
        Event(kind="item.completed", subject="MEASURED", ts="2026-11-10T00:00:00Z"),
        Event(kind="item.completed", subject="NO-GIT", ts="2026-11-10T00:00:00Z"),
    ]
    calls = []

    def landed_lines(before, after):
        calls.append((before, after))
        return landed

    data = estimate_view.build(
        events,
        State(),
        clock.epoch("2026-11-11T00:00:00Z"),
        "",
        None,
        SimpleNamespace(landed_lines=landed_lines),
        1,
    )

    assert calls == [("aaa1111", "bbb2222")]
    assert data["unmeasured"] == 1
    assert data["calibrated"]["samples"] == 0
    assert data["filer"]["samples"] == 1
    assert data["filer"]["small_over_400"] == (1.0 if landed else 0.0)
    assert data["filer"]["within_one"] == (0.0 if landed else 1.0)


def test_estimate_backtest_uses_refiled_task_generation():
    rows = [
        ("REFILED", "task.added", "2026-11-01", {"estimate_lines": 900}),
        ("REFILED", "task.removed", "2026-11-02", {}),
        ("REFILED", "task.added", "2026-11-07", {"estimate_lines": 42}),
        (
            "REFILED",
            "worktree.merged",
            "2026-11-08",
            {"landed_before": "new", "landed_after": "head"},
        ),
        ("REFILED", "item.completed", "2026-11-09", {}),
        ("OPEN", "task.added", "2026-11-06", {"estimate_lines": 100}),
        ("OPEN", "worktree.merged", "2026-11-07", {"landed_before": "old", "landed_after": "head"}),
        ("OPEN", "item.completed", "2026-11-08", {}),
        ("OPEN", "task.removed", "2026-11-09", {}),
        ("OPEN", "task.added", "2026-11-10", {"estimate_lines": 200}),
    ]
    events = [
        Event(kind=kind, subject=item, ts=f"{day}T00:00:00Z", data=data)
        for item, kind, day, data in rows
    ]
    calls = []

    def landed_lines(before, after):
        calls.append((before, after))
        return 42

    probes = SimpleNamespace(landed_lines=landed_lines)
    data = estimate_view.build(
        events, State(), clock.epoch("2026-11-11T00:00:00Z"), "", None, probes, 1
    )

    assert calls == [("new", "head")]
    assert data["filer"]["samples"] == 1
    assert data["filer"]["small_samples"] == 1
    assert data["unmeasured"] == 0


def test_landed_lines_leaves_binary_changes_unmeasured(repo):
    before = git(repo, "rev-parse", "HEAD")
    (repo / "fixture.bin").write_bytes(b"\x00\xff\x01")
    git(repo, "add", "fixture.bin")
    git(repo, "commit", "-m", "Add a binary file")
    binary = git(repo, "rev-parse", "HEAD")
    (repo / "fixture.txt").write_text("One line\n", encoding="utf-8")
    git(repo, "add", "fixture.txt")
    git(repo, "commit", "-m", "Add a text file")
    mixed = git(repo, "rev-parse", "HEAD")

    probe = GitProbes(repo, 10, "2.0")
    assert probe.landed_lines(binary, mixed) == 1
    assert probe.landed_lines(before, binary) is None
    assert probe.landed_lines(before, mixed) is None


def test_landed_lines_counts_no_text_for_a_pure_move(repo):
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "mv", "README.md", "about\ttext.md")
    git(repo, "commit", "-m", "Move an unchanged text file")
    after = git(repo, "rev-parse", "HEAD")

    assert GitProbes(repo, 10, "2.0").landed_lines(before, after) == 0


@pytest.mark.parametrize(
    ("relative", "exclude"),
    [("docs/ddflow/LESSONS-SUMMARY.md", ()), ("custom/summary.md", ("custom/*.md",))],
)
def test_landed_lines_leaves_generated_views_out(repo, relative, exclude):
    before = git(repo, "rev-parse", "HEAD")
    path = repo / relative
    path.parent.mkdir(parents=True)
    path.write_text("One generated line\n", encoding="utf-8")
    git(repo, "add", relative)
    git(repo, "commit", "-m", "Add a generated view")
    after = git(repo, "rev-parse", "HEAD")

    assert GitProbes(repo, 10, "2.0", churn_exclude=exclude).landed_lines(before, after) == 0


def _constant_text(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _constant_text(node.left)
        right = _constant_text(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _call_argument(node: ast.Call, index: int, name: str) -> ast.AST | None:
    if index < len(node.args):
        return node.args[index]
    return next((keyword.value for keyword in node.keywords if keyword.arg == name), None)


def _bound_name(node: ast.AST) -> str | None:
    match node:
        case (
            ast.Name(id=name, ctx=ast.Store() | ast.Del())
            | ast.arg(arg=name)
            | ast.FunctionDef(name=name)
            | ast.AsyncFunctionDef(name=name)
            | ast.ClassDef(name=name)
            | ast.ExceptHandler(name=name)
            | ast.MatchAs(name=name)
            | ast.MatchStar(name=name)
            | ast.MatchMapping(rest=name)
        ):
            return name
        case ast.alias(asname=alias, name=name):
            return alias or name.partition(".")[0]
    return None


def _literal_module_bindings(
    tree: ast.Module, writes: Counter[str | None]
) -> dict[str, tuple[int, int, str]]:
    """Use unique top-level string assignments, without guessing about shadowed names."""
    if writes["*"]:
        return {}
    bindings = {}
    for statement in tree.body:
        match statement:
            case (
                ast.Assign(targets=[ast.Name(id=name)], value=node)
                | ast.AnnAssign(target=ast.Name(id=name), value=node)
            ):
                value = _constant_text(node)
                if writes[name] == 1 and value is not None:
                    assert statement.end_lineno is not None and statement.end_col_offset is not None
                    bindings[name] = (statement.end_lineno, statement.end_col_offset, value)
    return bindings


def _execution_children(node: ast.AST) -> Iterator[tuple[ast.AST, bool]]:
    """Mark children that run after their enclosing expression or definition."""
    if isinstance(node, ast.GeneratorExp):
        first, *rest = node.generators
        # Python evaluates the first iterable at creation and the rest on iteration.
        yield first.iter, False
        yield node.elt, True
        yield first.target, True
        yield from ((child, True) for child in (*first.ifs, *rest))
        return
    deferred: set[ast.AST] = set()
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        deferred.update(node.body)
    elif isinstance(node, ast.Lambda):
        deferred.add(node.body)
    yield from ((child, child in deferred) for child in ast.iter_child_nodes(node))


def _is_generator(function: ast.FunctionDef) -> bool:
    pending: deque[ast.AST] = deque(function.body)
    while pending:
        node = pending.popleft()
        if isinstance(node, ast.Yield | ast.YieldFrom):
            return True
        pending.extend(child for child, deferred in _execution_children(node) if not deferred)
    return False


def _generator_resumes(
    tree: ast.Module, writes: Counter[str | None], reads: Counter[str]
) -> dict[ast.AST, ast.Call]:
    """Resolve a generator's single direct module-level use through built-in next()."""
    if writes["next"] or writes["*"]:
        return {}
    created: dict[str, ast.Call | ast.GeneratorExp] = {}
    resumes: dict[ast.AST, ast.Call] = {}
    for statement in tree.body:
        match statement:
            case ast.Assign(
                targets=[ast.Name(id=name)], value=ast.Call() | ast.GeneratorExp() as value
            ) if writes[name] == reads[name] == 1:
                created[name] = value
            case ast.Expr(
                value=ast.Call(
                    func=ast.Name(id="next"), args=[ast.Name(id=name)], keywords=[]
                ) as call
            ) if name in created:
                resumes[created[name]] = call
            case ast.Expr(
                value=ast.Call(
                    func=ast.Name(id="next"),
                    args=[ast.Call() | ast.GeneratorExp() as value],
                    keywords=[],
                ) as call
            ):
                resumes[value] = call
    return resumes


def _direct_function_calls(
    tree: ast.Module, writes: Counter[str | None], resumes: dict[ast.AST, ast.Call]
) -> dict[ast.FunctionDef, list[ast.Call]]:
    definitions: dict[str, ast.FunctionDef] = {}
    calls: dict[ast.FunctionDef, list[ast.Call]] = {}
    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef):
            if writes[statement.name] == 1 and not statement.decorator_list:
                definitions[statement.name] = statement
        elif isinstance(statement, ast.Expr | ast.Assign | ast.AnnAssign):
            call = statement.value
            if isinstance(call, ast.Call) and len(call.args) == 1:
                argument = call.args[0]
                if isinstance(argument, ast.Call) and resumes.get(argument) is call:
                    call = argument
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
                function = definitions.get(call.func.id)
                if function is not None:
                    calls.setdefault(function, []).append(call)
    return calls


def _known_execution_sites(
    tree: ast.Module, writes: Counter[str | None]
) -> dict[ast.AST, ast.Call]:
    """Find known body execution points for direct module calls and generator resumes."""
    reads = Counter(
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    )
    resumes = _generator_resumes(tree, writes, reads)
    execution = {node: site for node, site in resumes.items() if isinstance(node, ast.GeneratorExp)}
    for function, sites in _direct_function_calls(tree, writes, resumes).items():
        if len(sites) != reads[function.name]:
            continue
        if _is_generator(function):
            if len(sites) == 1 and sites[0] in resumes:
                execution[function] = resumes[sites[0]]
            continue
        if len(sites) > 1:
            # An unconditional first call can fail before later module statements run.
            # For larger bodies the first invocation might take a different path.
            match function.body:
                case [ast.Expr(value=ast.Call()) | ast.Return(value=ast.Call())]:
                    pass
                case _:
                    continue
        execution[function] = sites[0]
    return execution


def _walk_with_deferred_bodies(
    tree: ast.Module, execution_sites: dict[ast.AST, ast.Call]
) -> Iterator[tuple[ast.AST, ast.Module | ast.Call | None]]:
    """Carry the module or known call site, with None for deferred bodies of unknown timing."""
    pending: deque[tuple[ast.AST, ast.Module | ast.Call | None]] = deque([(tree, tree)])
    while pending:
        node, execution = pending.popleft()
        yield node, execution
        invocation = execution_sites.get(node)
        pending.extend(
            (child, invocation if deferred else execution)
            for child, deferred in _execution_children(node)
        )


def _scoped_text(node: ast.AST | None, scope: dict[str, str | None]) -> str | None:
    if isinstance(node, ast.Name):
        return scope.get(node.id)
    return _constant_text(node)


def _formatted_part(part: ast.AST, scope: dict[str, str | None]) -> str:
    if isinstance(part, ast.Constant):
        return re.escape(part.value)
    if isinstance(part, ast.FormattedValue) and part.conversion == -1 and part.format_spec is None:
        text = _scoped_text(part.value, scope)
        if text is not None:
            return re.escape(text)
    return ".*"


def _relative_module_names(module_names: set[str], package: str) -> set[str]:
    spellings = set()
    for level in range(1, len(package.split(".")) + 1):
        dots = "." * level
        base = resolve_name(dots, package)
        for name in module_names:
            if name == base:
                spellings.add(dots)
            elif name.startswith(f"{base}."):
                spellings.add(dots + name[len(base) + 1 :])
    return spellings


def _unresolved_package_names(module_names: set[str], pattern: str) -> set[str]:
    """A relative import with an unknown package can start at any ancestor of the target."""
    leading_dots = re.match(r"(?:\\\.)+", pattern)
    if leading_dots is None:
        return set()
    dots = leading_dots.group().replace("\\", "")
    spellings = {dots}
    for name in module_names:
        suffix = name.partition(".")[2]
        while suffix:
            spellings.add(dots + suffix)
            suffix = suffix.partition(".")[2]
    return spellings


def _interpolated_import_matches(
    node: ast.Call,
    module_names: set[str],
    scope: dict[str, str | None],
    bindings: dict[str, tuple[int, int, str]],
    execution: ast.Module | ast.Call | None,
) -> bool:
    match node.func:
        case ast.Name(id=name) | ast.Attribute(attr=name) if name in {
            "import_module",
            "__import__",
        }:
            target = _call_argument(node, 0, "name")
        case _:
            return False
    if not isinstance(target, ast.JoinedStr):
        return False
    site = node if isinstance(execution, ast.Module) else execution
    scope = scope | {
        key: value
        for key, (line, column, value) in bindings.items()
        if site is None or (line, column) <= (site.lineno, site.col_offset)
    }
    parts = [_formatted_part(part, scope) for part in target.values]
    if not any(part.replace(r"\.", "") for part in parts if part != ".*"):
        return False  # Unknown components and separators alone identify no module.
    pattern = "".join(parts)
    package_argument = _call_argument(node, 1, "package") if name == "import_module" else None
    package = _scoped_text(package_argument, scope)
    if package:
        module_names = module_names | _relative_module_names(module_names, package)
    elif package_argument is not None and package is None:
        module_names = module_names | _unresolved_package_names(module_names, pattern)
    return any(re.fullmatch(pattern, module_name) for module_name in module_names)


def _planning_estimate_references(
    source: str, *, package: str | None = None, module: str | None = None
) -> list[int]:
    modules = (".core.complexity.", ".metrics.estimate.")
    fields = {"estimate_lines", "complexity_estimate"}
    dynamic_imports = {"ddflow.core.complexity", "ddflow.services.metrics.estimate"}
    scope = {"__package__": package, "__name__": module}
    tree = ast.parse(source)
    writes = Counter(map(_bound_name, ast.walk(tree)))
    bindings = _literal_module_bindings(tree, writes)
    references = []
    for node, execution in _walk_with_deferred_bodies(tree, _known_execution_sites(tree, writes)):
        if isinstance(node, ast.Import | ast.ImportFrom):
            imported_from = node.module if isinstance(node, ast.ImportFrom) else ""
            if isinstance(node, ast.ImportFrom) and node.level and package:
                imported_from = resolve_name("." * node.level + (imported_from or ""), package)
            imported = [".".join(filter(None, (imported_from, alias.name))) for alias in node.names]
            if any(module in f".{name}." for name in imported for module in modules):
                references.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr in fields | {"complexity"}:
            references.append(node.lineno)
        elif isinstance(node, ast.Constant | ast.BinOp):
            if _constant_text(node) in fields | dynamic_imports:
                references.append(node.lineno)
        elif isinstance(node, ast.Call) and _interpolated_import_matches(
            node, dynamic_imports, scope, bindings, execution
        ):
            references.append(node.lineno)
    return references


@pytest.mark.parametrize(
    "source",
    [
        "import ddflow.core.complexity as model",
        "from ddflow.core.complexity import Estimate",
        "from ...core import complexity as model",
        "from ddflow.services.metrics import estimate as model",
        "import ddflow.core; model = ddflow.core.complexity.estimate(item)",
    ],
)
def test_planning_estimate_guard_detects_import_and_attribute_forms(source):
    assert _planning_estimate_references(source)


@pytest.mark.parametrize(
    ("source", "package"),
    [
        ("from . import estimate as model", "ddflow.services.metrics"),
        ("from .complexity import estimate", "ddflow.core"),
    ],
)
def test_planning_estimate_guard_detects_relative_imports(source, package):
    assert _planning_estimate_references(source, package=package)


@pytest.mark.parametrize(
    ("binding", "argument", "matches"),
    [
        ('base = "ddflow.core"', 'f"{base}.complexity"', True),
        ('base = "ddflow"', 'f"{base}.core.complexity"', True),
        ('name = "complexity"', 'f".core.{name}", package="ddflow"', True),
        ('package = "ddflow"\nname = "complexity"', 'f".core.{name}", package=package', True),
        ('package = "ddflow"\nname = "engine"', 'f".unrelated.{name}", package=package', False),
        ("", 'f"{name}"', False),
        ("", 'f"{namespace}.{name}"', False),
        ('base = "unrelated"', 'f"{base}.complexity"', False),
    ],
)
def test_planning_estimate_guard_detects_interpolated_module_prefix(binding, argument, matches):
    source = f"import importlib\n{binding}\nmodule = importlib.import_module({argument})\n"
    expected = [source.count("\n")] if matches else []
    assert _planning_estimate_references(source, package="ddflow.services.gates") == expected


@pytest.mark.parametrize(
    ("source", "references"),
    [
        pytest.param(
            'def load():\n    return importlib.import_module(f"{base}.{name}")\n'
            'base = "ddflow.core"\nname = "complexity"\nload()',
            [2],
            id="late-function",
        ),
        pytest.param(
            'def load():\n    return importlib.import_module(f"{base}.{name}")\n'
            'load()\nbase = "ddflow.core"\nname = "complexity"',
            [],
            id="early-direct-call",
        ),
        pytest.param(
            'def load():\n    return importlib.import_module(f"{base}.{name}")\n'
            'load()\nbase = "ddflow.core"\nname = "complexity"\nload()',
            [],
            id="early-call-preempts-late-call",
        ),
        pytest.param(
            'def load(enabled):\n    if enabled:\n        return importlib.import_module(f"{base}.{name}")\n'
            'load(False)\nbase = "ddflow.core"\nname = "complexity"\nload(True)',
            [3],
            id="conditional-first-call-can-return",
        ),
        pytest.param(
            'def load():\n    return importlib.import_module(f"{base}.{name}")\n'
            'if False:\n    load()\nbase = "ddflow.core"\nname = "complexity"\nif True:\n    load()',
            [2],
            id="conditional-module-call-sites",
        ),
        pytest.param(
            'def load():\n    return importlib.import_module(f"{base}.{name}")\n'
            'alias = load\nbase = "ddflow.core"\nname = "complexity"\nalias()',
            [2],
            id="aliased-call",
        ),
        pytest.param(
            'def load():\n    importlib.import_module(f"{base}.{name}")\n    yield\n'
            'gen = load()\nbase = "ddflow.core"\nname = "complexity"\nnext(gen)',
            [2],
            id="generator-resumed-after-binding",
        ),
        pytest.param(
            'def load():\n    importlib.import_module(f"{base}.{name}")\n    yield\n'
            'gen = load()\nnext(gen)\nbase = "ddflow.core"\nname = "complexity"',
            [],
            id="generator-resumed-before-binding",
        ),
        pytest.param(
            'gen = (importlib.import_module(f"{base}.{name}") for _ in (0,))\n'
            'base = "ddflow.core"\nname = "complexity"\nnext(gen)',
            [1],
            id="generator-expression-body-deferred",
        ),
        pytest.param(
            'gen = (importlib.import_module(f"{base}.{name}") for _ in (0,))\n'
            'next(gen)\nbase = "ddflow.core"\nname = "complexity"',
            [],
            id="generator-expression-resumed-before-binding",
        ),
        pytest.param(
            'next(importlib.import_module(f"{base}.{name}") for _ in (0,))\n'
            'base = "ddflow.core"\nname = "complexity"',
            [],
            id="generator-expression-consumed-immediately",
        ),
        pytest.param(
            'def load():\n    importlib.import_module(f"{base}.{name}")\n    yield\n'
            'next(load())\nbase = "ddflow.core"\nname = "complexity"',
            [],
            id="generator-function-consumed-immediately",
        ),
        pytest.param(
            'gen = (_ for _ in importlib.import_module(f"{base}.{name}"))\n'
            'base = "ddflow.core"\nname = "complexity"',
            [],
            id="generator-expression-outer-iterable-eager",
        ),
        pytest.param(
            "def load():\n    def generate():\n        yield\n"
            '    return importlib.import_module(f"{base}.{name}")\n'
            'load()\nbase = "ddflow.core"\nname = "complexity"',
            [],
            id="nested-generator-does-not-defer-call",
        ),
        pytest.param(
            'base = "ddflow.core"; name = "complexity"; importlib.import_module(f"{base}.{name}")',
            [1],
            id="same-line",
        ),
        pytest.param(
            'importlib.import_module(f"{base}.{name}"); base = "ddflow.core"; name = "complexity"',
            [],
            id="same-line-used-first",
        ),
        pytest.param(
            'def load(module=importlib.import_module(f"{base}.{name}")):\n    return module\n'
            'base = "ddflow.core"\nname = "complexity"',
            [],
            id="eager-default",
        ),
        pytest.param(
            'def load(base, name):\n    return importlib.import_module(f"{base}.{name}")\n'
            'base = "ddflow.core"\nname = "complexity"',
            [],
            id="shadowed",
        ),
        pytest.param(
            'base = "ddflow.core"\nname = "complexity"\nbase = "unrelated"\nname = "driver"\n'
            'importlib.import_module(f"{base}.{name}")',
            [],
            id="reassigned",
        ),
    ],
)
def test_planning_estimate_guard_respects_binding_evaluation_order(source, references):
    assert _planning_estimate_references(source) == references


def test_planning_estimate_guard_uses_resolved_relative_prefix():
    source = (
        'import importlib\nprefix = ".core"\nname = "complexity"\n'
        'def load(package):\n    return importlib.import_module(f"{prefix}.{name}", package=package)\n'
    )

    assert _planning_estimate_references(source, package="ddflow.services.gates") == [5]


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
