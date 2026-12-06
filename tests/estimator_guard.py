"""AST helpers for the planning-estimate dependency guard."""

import ast
import re
from collections import Counter, deque
from collections.abc import Iterator
from importlib.util import resolve_name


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
