"""Shared measurements and baseline readers for the tests/test_architecture_*.py guards.

Split from tests/test_architecture_guards.py (rule r-small-files): the counters (`_Sites`
and the census functions), the committed-baseline readers and the ratchet comparison live
here; the guards that use them are in test_architecture_guards.py (the ratchet),
test_architecture_import_contracts.py and test_architecture_counters.py. The how and why
of the ratchets is in the docstring of test_architecture_guards.py.

RENAME MAP (pytest node ids; every id keeps its name and parametrization, only the module changes):
  unchanged in tests/test_architecture_guards.py: test_ratchet
  tests/test_architecture_guards.py::<name> -> tests/test_architecture_import_contracts.py::<name> for: test_import_contracts, test_every_extra_has_a_contract, test_a_split_allowlist_joins_one_file_per_source_module
  tests/test_architecture_guards.py::<name> -> tests/test_architecture_counters.py::<name> for: test_counter_counts_what_it_says, test_duplicate_parser_refuses_a_run_that_measured_nothing, test_kept_unreferenced_functions_are_still_defined_and_unreferenced, test_the_unreferenced_census_counts_what_it_says, test_every_guard_has_its_own_baseline_file_and_nothing_else_is_there, test_a_per_module_ratchet_compares_each_module_with_its_own_file, test_every_per_module_baseline_is_a_positive_count_in_its_own_file, test_a_counter_whose_last_module_reached_zero_has_no_directory
"""

from __future__ import annotations

import ast
import configparser
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "ddflow"

#: The committed baselines, one file per guard. A counter's number is in
#: `<counter>.toml`: lower it in the same change that removes the sites (the failure
#: message prints the exact value), never raise it. The functions kept unreferenced on
#: purpose are in `unreferenced_functions.toml`, each contract's import allowlist in
#: `importlinter-<contract>.toml` (a directory of one file per source module for the
#: SPLIT_CONTRACTS).
BASELINES = ROOT / "tests" / "guard_baselines"

#: The one module each pattern belongs in. Sites there are the interface, not a violation.
HOMES: dict[str, frozenset[str]] = {
    # `mcpshim.child` and `mcpshim.wire`: the shim is stdlib-only (D-soft-upgrade-architecture), starts
    # before and outlives the worker it supervises, so it cannot import `adapters.proc` (the same
    # permanent homes `importlinter-subprocess-home` lists). Operator decision 2026-11-17.
    "subprocess_calls": frozenset(
        {
            "ddflow.adapters.proc",
            "ddflow.adapters.proc_server",
            "ddflow.mcpshim.child",
            "ddflow.mcpshim.wire",
        }
    ),
    "git_argv": frozenset({"ddflow.adapters.git", "ddflow.mcpshim.wire"}),
    "write_text": frozenset({"ddflow.infra.fsio"}),
    "tempfile": frozenset({"ddflow.adapters.fsio"}),
    "os_replace": frozenset({"ddflow.adapters.fsio", "ddflow.adapters.fs"}),
    "fcntl": frozenset({"ddflow.adapters.fsio"}),
    "hashlib": frozenset({"ddflow.adapters.digest"}),
    "tomlkit": frozenset({"ddflow.adapters.toml"}),
    "time_parse": frozenset({"ddflow.core.clock"}),
}

#: Every counter test_ratchet holds; each has its baseline in BASELINES/<counter>.toml, or
#: -- for the PER_MODULE ones -- in BASELINES/<counter>/<dotted module>.toml.
COUNTERS: tuple[str, ...] = (
    *HOMES,
    "deferred_imports",
    "complexity_d_or_worse",
    "duplicate_code_clusters",
    "unreferenced_functions",
    "text_io_no_encoding",
    "ble001",
    "s110",
    "t201",
    "pth",
)

#: The counters whose sites sit in one module each, so their baseline is one file per
#: module. (A duplicate-code cluster spans modules and an unreferenced function list is
#: short: those two keep a single file.)
PER_MODULE: tuple[str, ...] = (
    *HOMES,
    "deferred_imports",
    "complexity_d_or_worse",
    "text_io_no_encoding",
    "ble001",
    "s110",
    "t201",
    "pth",
)

#: Pinned so the count means the same thing on every machine: no rc file is read, no
#: stats are persisted under the home directory, and six lines is the smallest cluster.
DUPLICATE_ARGS = [
    "--rcfile=/dev/null",
    "--persistent=n",
    "--score=n",
    "--disable=all",
    "--enable=duplicate-code",
    "--min-similarity-lines=6",
    "--ignore-comments=y",
    "--ignore-docstrings=y",
    "--ignore-imports=y",
    "--ignore-signatures=y",
]

_PROCESS_CALLS = frozenset(
    {
        "subprocess.run",
        "subprocess.Popen",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.getoutput",
        "subprocess.getstatusoutput",
        "os.system",
        "os.popen",
        "ddflow.infra.proc.run",
        "ddflow.infra.proc.popen",
    }
)


#: pathlib CALLS whose result is a `Path` -- the constructor and the methods that return
#: one, deterministically, so `_resolve` types them `pathlib.Path` and a `.replace` on the
#: result (``Path("a").replace(dst)``, or a chain ``p.replace(a).replace(b)``) is counted as
#: an atomic rename, not just `os.replace`. The set is only the pathlib API by name; a
#: `Path` held in a variable whose type an AST visit cannot resolve (a parameter, `self.path`)
#: is out of reach, and is enforced by routing the rename through `replace_path` instead.
_PATH_RESULT = frozenset(
    {
        "pathlib.Path",
        "pathlib.PurePath",
        "pathlib.Path.with_name",
        "pathlib.Path.with_suffix",
        "pathlib.Path.with_stem",
        "pathlib.Path.with_segments",
        "pathlib.Path.rename",
        "pathlib.Path.replace",
        "pathlib.Path.resolve",
        "pathlib.Path.absolute",
        "pathlib.Path.expanduser",
        "pathlib.Path.relative_to",
        "pathlib.Path.readlink",
        "pathlib.Path.joinpath",
        "pathlib.Path.cwd",
        "pathlib.Path.home",
    }
)

#: pathlib ATTRIBUTE whose value is a `Path` (a property, not a call, so it is not in
#: `_PATH_RESULT`): ``Path("a").parent.replace(dst)`` is a `Path.replace` too.
_PATH_ATTRS = frozenset({"parent", "parents"})


#: Methods that parse a timestamp; counted outside `core.clock` as `time_parse`.
_TIME_PARSERS = frozenset({"fromisoformat", "strptime"})

#: Modules whose every use is counted under their own name.
_MODULE_USES = ("tempfile", "fcntl", "hashlib", "tomlkit")

#: The ruff rules AU-ruff-widen enables with a shrink-only baseline, one per-module counter
#: per rule group. A counter's sites are its rule's violations, module by module; `t201`
#: counts `print()` only OUTSIDE `ddflow.surfaces` (there it is the interface), which
#: ruff.toml's `[lint.per-file-ignores]` already suppresses, so surfaces never reach the counter.
_RUFF_SELECT = ("BLE001", "S110", "T201", "PTH")
#: ruff code prefix -> the counter it falls under ("T2" covers T201/T203, "PTH" the pathlib rules).
_RUFF_KIND = {"BLE": "ble001", "S11": "s110", "T2": "t201", "PTH": "pth"}


def _modules() -> list[Path]:
    return sorted(p for p in PKG.rglob("*.py") if "__pycache__" not in p.parts)


def _dotted(path: Path) -> str:
    parts = list(path.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


class _Sites(ast.NodeVisitor):
    """Collect the sites of each counted pattern in one module, resolving names through
    the module's imports scope by scope (`P` is `infra.proc` in one function of
    surfaces/mcp.py and `services.prompts` in the next)."""

    def __init__(self, module: str, is_package: bool) -> None:
        self.module = module
        self.package = module if is_package else module.rpartition(".")[0]
        self.scopes: list[dict[str, str]] = [{}]
        self.depth = 0  # function nesting
        self.sites: dict[str, list[int]] = {k: [] for k in HOMES}
        self.sites["deferred_imports"] = []
        self.sites["text_io_no_encoding"] = []

    # -- name resolution ------------------------------------------------------------
    def _absolute(self, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        base = self.package.split(".")
        base = base[: len(base) - (node.level - 1)]
        return ".".join(base + ([node.module] if node.module else []))

    def _bind(self, name: str, target: str) -> None:
        self.scopes[-1][name] = target

    def _resolve(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            for scope in reversed(self.scopes):
                if node.id in scope:
                    return scope[node.id]
            return None
        if isinstance(node, ast.Attribute):
            base = self._resolve(node.value)
            if base == "pathlib.Path" and node.attr in _PATH_ATTRS:
                return "pathlib.Path"
            return f"{base}.{node.attr}" if base else None
        if isinstance(node, ast.Call):
            return "pathlib.Path" if self._resolve(node.func) in _PATH_RESULT else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return "pathlib.Path" if self._resolve(node.left) == "pathlib.Path" else None
        if isinstance(node, ast.Subscript):
            return "pathlib.Path" if self._resolve(node.value) == "pathlib.Path" else None
        return None

    # -- imports --------------------------------------------------------------------
    # An import statement binds a name; it is not itself a use. `import hashlib` and two
    # calls are two sites, as are `from hashlib import sha256` and two calls.
    def visit_Import(self, node: ast.Import) -> None:
        if self.depth:
            self.sites["deferred_imports"].append(node.lineno)
        for alias in node.names:
            if alias.asname:
                self._bind(alias.asname, alias.name)
            else:
                top = alias.name.split(".")[0]
                self._bind(top, top)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if self.depth:
            self.sites["deferred_imports"].append(node.lineno)
        mod = self._absolute(node)
        for alias in node.names:
            self._bind(alias.asname or alias.name, f"{mod}.{alias.name}")

    # -- scopes ---------------------------------------------------------------------
    def _function(self, node: ast.AST) -> None:
        self.scopes.append({})
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1
        self.scopes.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function
    visit_Lambda = _function

    # -- uses -----------------------------------------------------------------------
    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name):  # tempfile.mkstemp, hashlib.sha256, ...
            base = self._resolve(node.value)
            if base in _MODULE_USES:
                self.sites[base].append(node.lineno)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:  # sha256 after `from hashlib import`
        name = self._resolve(node)
        if name and "." in name and name.split(".")[0] in _MODULE_USES:
            self.sites[name.split(".")[0]].append(node.lineno)

    def visit_Call(self, node: ast.Call) -> None:
        name = self._resolve(node.func)
        if name in _PROCESS_CALLS:
            self.sites["subprocess_calls"].append(node.lineno)
        if name in ("os.replace", "pathlib.Path.replace"):
            self.sites["os_replace"].append(node.lineno)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "write_text":
            self.sites["write_text"].append(node.lineno)
        # `.read_text(...)` / `.write_text(...)` without `encoding=` reads and writes text in
        # the platform's locale encoding (r-tell-dont-discover): the encoding must be named and
        # not literally None, which is the locale default by another name.
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("read_text", "write_text"):
            enc = next((kw.value for kw in node.keywords if kw.arg == "encoding"), None)
            if enc is None or (isinstance(enc, ast.Constant) and enc.value is None):
                self.sites["text_io_no_encoding"].append(node.lineno)
        # `datetime.fromisoformat`, `date.fromisoformat`, `datetime.strptime`: a timestamp
        # parsed outside `core.clock` (B-uni-clock), by any receiver -- or by a name bound
        # to one (`from time import strptime`).
        if (isinstance(node.func, ast.Attribute) and node.func.attr in _TIME_PARSERS) or (
            isinstance(node.func, ast.Name)
            and (name or "").rpartition(".")[2] in _TIME_PARSERS
            and "." in (name or "")
        ):
            self.sites["time_parse"].append(node.lineno)
        self.generic_visit(node)

    def _sequence(self, node: ast.List | ast.Tuple) -> None:
        first = node.elts[0] if node.elts else None
        if isinstance(first, ast.Constant) and first.value == "git":
            self.sites["git_argv"].append(node.lineno)
        self.generic_visit(node)

    visit_List = _sequence
    visit_Tuple = _sequence


def _ast_sites() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {k: [] for k in (*HOMES, "deferred_imports", "text_io_no_encoding")}
    for path in _modules():
        module = _dotted(path)
        visitor = _Sites(module, path.name == "__init__.py")
        visitor.visit(ast.parse(path.read_text("utf-8"), str(path)))
        rel = path.relative_to(ROOT)
        for kind, lines in visitor.sites.items():
            if module in HOMES.get(kind, ()):
                continue
            out[kind].extend(f"{rel}:{line}" for line in sorted(lines))
    return out


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FROM_IMPORT = re.compile(r"\bfrom\s+[A-Za-z_][A-Za-z0-9_.]*\s+import\s+(.+)")
_IMPORT = re.compile(r"\bimport\s+([A-Za-z_][A-Za-z0-9_.]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_.]*)*)")


def _explicit_all_names(node: ast.expr | None) -> set[str]:
    """Names named explicitly by an `__all__` list/tuple."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _explicit_all_names(node.left) | _explicit_all_names(node.right)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return {
            elt.value
            for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        }
    return set()


def _import_string_names(value: str) -> set[str]:
    """Names in reference-shaped Python import strings; plain/dotted data stays ignored."""
    names: set[str] = set()
    if match := _FROM_IMPORT.search(value):
        for imported in match.group(1).split(","):
            name = imported.strip().split(" as ", 1)[0]
            names.add(name.rpartition(".")[2])
    if match := _IMPORT.search(value):
        for imported in match.group(1).split(","):
            name = imported.strip().split(" as ", 1)[0]
            names.add(name.rpartition(".")[2])
    return names


def _node_references(n: ast.AST) -> set[str]:
    """Reference names carried by one AST node."""
    if isinstance(n, ast.Name):
        return {n.id}
    if isinstance(n, ast.Attribute):
        return {n.attr}
    if isinstance(n, ast.alias):
        return set(filter(None, (n.name.rpartition(".")[2], n.asname)))
    if isinstance(n, ast.Assign):
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in n.targets):
            return _explicit_all_names(n.value)
    if isinstance(n, ast.AnnAssign):
        if isinstance(n.target, ast.Name) and n.target.id == "__all__":
            return _explicit_all_names(n.value)
    if isinstance(n, ast.AugAssign):
        if isinstance(n.target, ast.Name) and n.target.id == "__all__":
            return _explicit_all_names(n.value)
    if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
        call = n.value
        if (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "__all__"
            and call.func.attr in ("append", "extend")
        ):
            out: set[str] = set()
            for arg in call.args:
                out |= _explicit_all_names(arg)
            return out
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return _import_string_names(n.value)
    return set()


def _registration_decorator(node: ast.AST) -> bool:
    """Whether a decorator is an explicit registration, not an ordinary wrapper."""
    fn = node.func if isinstance(node, ast.Call) else node
    if isinstance(fn, ast.Name):
        return fn.id in {"rule", "register"}
    return isinstance(fn, ast.Attribute) and fn.attr in {"rule", "register"}


def _unreferenced(sources: dict[str, str]) -> list[str]:
    """`path:line name` of each module-level function that has no AST reference.

    Plain names and dict keys in string literals are data, not Python references.
    Import strings and explicit `__all__` lists are reference-shaped and count.
    By name, not by binding: a name used anywhere counts as used everywhere, so this
    under-reports and never calls live code dead."""
    defs: list[tuple[str, int, str]] = []
    used: set[str] = set()
    for path, text in sources.items():
        tree = ast.parse(text, path)
        defs += [
            (path, n.lineno, n.name)
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not any(_registration_decorator(d) for d in n.decorator_list)
            # Only a registration decorator consumes the definition; cache-style wrappers
            # (and unknown decorators) still need a caller or an explicit kept entry.
        ]
        for n in ast.walk(tree):
            used.update(_node_references(n))
    return [
        f"{path}:{line} {name}"
        for path, line, name in defs
        if name not in used and not name.startswith("__")
    ]


def _unreferenced_functions() -> list[str]:
    found = _unreferenced({str(p.relative_to(ROOT)): p.read_text("utf-8") for p in _modules()})
    kept = _kept_unreferenced()
    return [f for f in found if _kept_key(f) not in kept]


def _kept_key(site: str) -> str:
    where, _, name = site.partition(" ")
    return f"{where.rpartition(':')[0]}:{name}"


_CACHE: dict[str, list[str]] = {}


def _sites(kind: str) -> list[str]:
    if not _CACHE:
        _CACHE.update(_ast_sites())
    return _CACHE[kind]


def _complex_functions() -> list[str]:
    cc = pytest.importorskip("radon.complexity", reason="radon (a dev dependency) is not installed")
    out = []
    for path in _modules():
        rel = path.relative_to(ROOT)
        # cc_visit lists every function and method once, plus a block per class whose
        # methods are those same entries again: count functions only, as `radon cc` does.
        for fn in cc.cc_visit(path.read_text("utf-8")):
            if hasattr(fn, "methods"):
                continue
            if fn.complexity > 20:  # radon's grade D starts at 21
                out.append(f"{rel}:{fn.lineno} {fn.name} CC {fn.complexity}")
    return out


def _duplicate_clusters() -> list[str]:
    pytest.importorskip("pylint", reason="pylint (a dev dependency) is not installed")
    proc = subprocess.run(
        [sys.executable, "-m", "pylint", *DUPLICATE_ARGS, "ddflow"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=300,
        check=False,
    )
    return _parse_duplicates(proc.returncode, proc.stdout + proc.stderr)


def _parse_duplicates(returncode: int, output: str) -> list[str]:
    """The R0801 clusters in pylint's text output, each as its `module:[lines]` members.

    pylint's exit status is a bit mask: 1 fatal, 2 error, 32 usage error; 4, 8 and 16
    only say which message categories were emitted. A run with any of the first three
    did not measure anything, and its empty output must not read as "no clusters" (the
    ratchet would then ask for a baseline of 0 and stop guarding)."""
    assert not returncode & (1 | 2 | 32), f"pylint could not run (exit {returncode}):\n{output}"
    clusters: list[list[str]] = []
    current: list[str] | None = None
    for line in output.splitlines():
        if "R0801" in line:
            current = []
            clusters.append(current)
        elif current is not None and line.startswith("=="):
            current.append(line[2:])
        else:
            current = None
    assert all(clusters), f"an R0801 message without its members:\n{output}"
    return [" ~ ".join(c) for c in clusters]


def _measure(kind: str) -> list[str]:
    if kind == "complexity_d_or_worse":
        return _complex_functions()
    if kind == "duplicate_code_clusters":
        return _duplicate_clusters()
    if kind == "unreferenced_functions":
        return _unreferenced_functions()
    if kind in _RUFF_KIND.values():
        return _ruff_sites()[kind]
    return _sites(kind)


_RUFF_CACHE: dict[str, list[str]] = {}


def _ruff_bin() -> list[str]:
    """The argv prefix that runs this repository's ruff, reuse the ci ruff resolver so the
    ruff the check uses is the ruff this measure uses."""
    from ddflow.services.ci import ruff as _ci_ruff

    return _ci_ruff.ruff_bin(ROOT)


def _ruff_sites() -> dict[str, list[str]]:
    """The AU-ruff-widen counters, one site per violation as `ddflow/a.py:line`. The ruff run
    is shared: `--output-format=json` over the four new rule groups, each violation bucketed by
    ``_RUFF_KIND``; an outcome that is not clean and not a violations-only run is "ruff could
    not run", skipped, never read as zero."""
    if _RUFF_CACHE:  # measured once: it holds all four kind keys, so "not yet" is an empty dict
        return _RUFF_CACHE
    args = _ruff_bin()
    if not args:
        pytest.skip("ruff (a dev dependency) is not installed")
    try:
        proc = subprocess.run(
            [*args, "check", "--select", ",".join(_RUFF_SELECT), "--output-format=json", "ddflow"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.skip("ruff did not finish in 180s (checking the new rule groups)")
    if proc.returncode not in (0, 1):  # 1 = violations found (still measured); 0 = clean
        pytest.skip(f"ruff could not run (exit {proc.returncode}):\n{proc.stderr}")
    root = ROOT.resolve()
    out = {k: [] for k in _RUFF_KIND.values()}
    for row in json.loads(proc.stdout) if proc.stdout.strip() else []:
        for prefix, kind in _RUFF_KIND.items():
            if row["code"].startswith(prefix):
                fn = Path(row["filename"])
                rendered = fn.resolve().relative_to(root) if fn.is_absolute() else fn
                # `print()` in `ddflow/surfaces` is the interface, not a violation
                # ("T20 (outside surfaces)"), so it never reaches the `t201` baseline.
                if kind == "t201" and rendered.parts[:2] == ("ddflow", "surfaces"):
                    break
                out[kind].append(f"{rendered}:{row['location']['row']}")
                break
    _RUFF_CACHE.update(out)
    return _RUFF_CACHE


def _baseline_path(name: str) -> Path:
    return BASELINES / f"{name}.toml"


def _module_baseline_path(kind: str, module: str) -> Path:
    return BASELINES / kind / f"{module}.toml"


def _module_of(site: str) -> str:
    """The dotted module a counted site (`ddflow/x/y.py:12 ...`) is in."""
    return _dotted(ROOT / site.split(":", 1)[0])


def _by_module(sites: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for site in sites:
        out.setdefault(_module_of(site), []).append(site)
    return out


def _module_baselines(kind: str) -> dict[str, int]:
    """{module: baseline} from `<kind>/*.toml`; a module with no file has none."""
    out: dict[str, int] = {}
    directory = BASELINES / kind  # absent once its last module reached zero: git keeps no empty dir
    for path in sorted(directory.glob("*.toml")) if directory.is_dir() else ():
        rel = path.relative_to(ROOT)
        data = tomllib.loads(path.read_text("utf-8"))
        assert set(data) == {"baseline"}, (
            f"{rel} holds {sorted(data)}; it must hold exactly baseline"
        )
        value = data["baseline"]
        assert type(value) is int and value > 0, (
            f"{rel}: baseline must be a count above zero, not {value!r} "
            "(a module with no sites has no file: delete it)"
        )
        out[path.stem] = value
    return out


def _read_baseline(name: str, keys: set[str]) -> dict:
    """The baseline file `name`, which must hold exactly `keys` (a misspelt key would
    otherwise read as a missing baseline, or be ignored)."""
    path = _baseline_path(name)
    rel = path.relative_to(ROOT)
    assert path.is_file(), f"{rel} is missing: every guard reads its baseline from its own file"
    data = tomllib.loads(path.read_text("utf-8"))
    assert set(data) == keys, f"{rel} holds {sorted(data)}; it must hold exactly {sorted(keys)}"
    return data


def _baseline(kind: str) -> int:
    keys = {"baseline", "kept"} if kind == "unreferenced_functions" else {"baseline"}
    value = _read_baseline(kind, keys)["baseline"]
    assert type(value) is int and value >= 0, (
        f"{_baseline_path(kind).relative_to(ROOT)}: baseline must be a count, not {value!r}"
    )
    return value


def _kept_unreferenced() -> dict[str, str]:
    """Unreferenced on purpose, each with the task that wires it in."""
    kept = _read_baseline("unreferenced_functions", {"baseline", "kept"})["kept"]
    assert isinstance(kept, dict) and all(isinstance(v, str) for v in kept.values()), kept
    return kept


#: The contracts whose allowlist is a directory `importlinter-<contract>/<dotted source
#: module>.toml`, so tasks shrinking different modules never edit one file. The others
#: stay one file, `importlinter-<contract>.toml`.
SPLIT_CONTRACTS = frozenset({"surfaces-through-api", "subprocess-home", "fsio-home"})


def _entries(path: Path) -> list[str]:
    rel = path.relative_to(ROOT)
    assert path.is_file(), f"{rel} is missing: every guard reads its baseline from its own file"
    data = tomllib.loads(path.read_text("utf-8"))
    assert set(data) == {"ignore_imports"}, (
        f"{rel} holds {sorted(data)}; it must hold exactly ignore_imports"
    )
    entries = data["ignore_imports"]
    assert isinstance(entries, list) and all(isinstance(e, str) for e in entries), entries
    return entries


def _allowlist(contract: str) -> list[str]:
    """The `ignore_imports` entries of one `.importlinter` contract. A split contract's
    come from one file per source module (absent once the module reached zero)."""
    if contract not in SPLIT_CONTRACTS:
        return _entries(_baseline_path(f"importlinter-{contract}"))
    directory = BASELINES / f"importlinter-{contract}"
    out: list[str] = []
    for path in sorted(directory.glob("*.toml")) if directory.is_dir() else ():
        entries = _entries(path)
        assert entries, f"{path.relative_to(ROOT)} is empty: a module with no entries has no file"
        wrong = [e for e in entries if e.split(" -> ")[0] != path.stem]
        assert not wrong, f"{path.relative_to(ROOT)} holds entries of other modules: {wrong}"
        out += entries
    return out


def _hint(kind: str) -> str:
    return (
        "P-unify is retiring; use the shared interface"
        + (f" ({', '.join(sorted(HOMES[kind]))})" if kind in HOMES else "")
        + " instead."
    )


def _ratchet_problems(
    kind: str, sites: list[str], baselines: dict[str, int]
) -> tuple[list[str], list[str]]:
    """(above, below): what a module-by-module comparison finds wrong, as messages."""
    found = _by_module(sites)
    above: list[str] = []
    below: list[str] = []
    for module in sorted(found.keys() | baselines.keys()):
        count, baseline = len(found.get(module, ())), baselines.get(module, 0)
        path = _module_baseline_path(kind, module).relative_to(ROOT)
        if count > baseline:
            above.append(
                f"{kind}: {count} sites in {module}, the baseline is {baseline}. New code used "
                f"a pattern {_hint(kind)} Every current site there:\n  "
                + "\n  ".join(found[module])
            )
        elif count < baseline:
            below.append(
                f"{kind}: {count} sites in {module}, below the baseline of {baseline}. Good -- "
                + (
                    f"now delete {path} in this same change, so the sites cannot grow back."
                    if not count
                    else f"now lower it: set baseline = {count} in {path} in this same change, "
                    "so the sites cannot grow back."
                )
            )
    return above, below


def _importlinter() -> configparser.ConfigParser:
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(ROOT / ".importlinter", encoding="utf-8")
    return ini


def _contracts(
    ini: configparser.ConfigParser | None = None,
) -> dict[str, configparser.SectionProxy]:
    if ini is None:
        ini = _importlinter()
    prefix = "importlinter:contract:"
    return {name[len(prefix) :]: ini[name] for name in ini.sections() if name.startswith(prefix)}


def _two_homes(contract: str) -> str:
    home = f"tests/guard_baselines/importlinter-{contract}"
    home += "/<source module>.toml" if contract in SPLIT_CONTRACTS else ".toml"
    return f".importlinter lists ignore_imports for {contract}: move them to {home}, their one home"
