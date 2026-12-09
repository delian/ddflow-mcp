"""A hard-coded agent name or harness path outside ``ddflow/harnesses/`` fails this test.

Everything ddflow knows about one agent lives in its descriptor (``ddflow/harnesses/<id>.toml``,
``services/harnessreg``); code that names an agent, or the directory an agent keeps its files
in, is the parallel table the descriptors replaced. A string constant (not a docstring or a
comment) that equals a descriptor id, or sits under a directory a descriptor names, is a site.

It is a ratchet, like the project's other pattern counters: ``BASELINE`` lists each file that
still holds sites, how many, and why that one is not a descriptor read. The count may only go
down; a new file with a site, or one more site in a listed file, fails.
"""

from __future__ import annotations

import ast
from pathlib import Path

from ddflow.services import harnessreg as HR

PKG = Path(__file__).resolve().parents[1] / "ddflow"

#: file (relative to the repo) -> (sites, why they are not descriptor reads)
BASELINE: dict[str, tuple[int, str]] = {
    "ddflow/config_sections/harness.py": (
        1,
        "the shipped default of [harness].suspended: the operator's 2026-11-14 decision "
        "(D-zcode-support-suspended-2026-11-14) that the glm harness is suspended; a decision "
        "about one agent, not a read of its descriptor, and a config layer may not import services",
    ),
    "ddflow/mcpshim/clients.py": (
        31,
        "the shim's own stdlib table: the clientInfo.name strings clients send (kilo, opencode, "
        "cline, goose... coincide with descriptor ids) and the `harness` join column, one site "
        "for each agent with a row, so grok.toml's row adds one; the shim must not import the "
        "descriptor loader (follow-up SU-client-table-descriptors)",
    ),
    "ddflow/surfaces/commands/setup.py": (
        11,
        "the --claude/--gemini aliases of `hooks install --harness` and the per-event "
        "`hooks` subcommands, kept until 1.0 (D-compat-r2)",
    ),
    "ddflow/services/claudehooks.py": (
        6,
        "the legacy hook table: the identities of hook entries already written into "
        "operators' settings files, kept byte for byte",
    ),
    "ddflow/services/harnessreg_schema.py": (
        6,
        "the hook-style vocabulary, moved with its constants out of harnessreg.py",
    ),
    "ddflow/adapters/reviewer_clients.py": (
        1,
        "the reviewer wire kind `gemini` (a route `kind`) is not a harness",
    ),
    "ddflow/services/leanagents.py": (
        1,
        "HARNESS = 'claude': the lean agent definitions are a claude-only template set",
    ),
    "ddflow/api/setup/hooks.py": (2, "the --claude/--gemini flag parameters of `hooks`"),
    "ddflow/services/adopt/_adopt.py": (
        1,
        "the CLAUDE.md pointer written when claude is adopted",
    ),
    "ddflow/services/adopt/_docs.py": (
        1,
        "the CLAUDE.md pointer written when claude is adopted",
    ),
    "ddflow/services/lanes/opencode.py": (2, "the opencode/kilo binaries in preference order"),
    "ddflow/services/swarm/lanehooks.py": (
        3,
        "the per-harness DOORS storage keys (claude, kilo, opencode)",
    ),
    "ddflow/services/hookwriters/__init__.py": (2, "the descriptor styles claude and gemini"),
    "ddflow/services/hookwriters/flatlist.py": (2, "the descriptor styles cursor and copilot"),
    "ddflow/services/mcpconfig.py": (2, "the MCP file shapes named after their first user"),
    "ddflow/surfaces/declared/hooks.py": (2, "the MCP `claude` flag argument of ddflow_hooks"),
    "ddflow/core/bookkeeping.py": (1, "bookkeeping paths ddflow itself never writes"),
    "ddflow/services/importer_harness.py": (
        1,
        "Claude Code's per-user project store, the source of a memory import",
    ),
    "ddflow/services/harness.py": (1, "Claude-only onboarding, replaced by B-hx-onboard-generic"),
    "ddflow/services/legacy.py": (1, "the legacy command-file glob an import reads"),
    "ddflow/surfaces/parsers/workflow.py": (1, "the default of `hooks run --harness` (compat)"),
    "ddflow/surfaces/declared/capflags.py": (
        1,
        "the `cursor` field name of capped reads (the paging cursor), not the Cursor harness",
    ),
    "ddflow/views/output_caps.py": (
        2,
        "the `cursor` key/flag of capped reads (the paging cursor), not the Cursor harness",
    ),
    "ddflow/services/export/kind_security.py": (
        1,
        "the `.github/SECURITY.md` path the security export names, not a descriptor read",
    ),
}


def _roots() -> set[str]:
    roots: set[str] = set()
    for h in HR.load():
        paths = [h.mcp.path, h.hooks.file if h.hooks else ""]
        for name in ("commands", "skills", "subagents", "worktrees"):
            sec = getattr(h, name)
            paths.append(getattr(sec, "dir", "") if sec else "")
        for raw in paths:
            p = raw.removeprefix("~/")
            # `.ddflow/` is ddflow's own directory (dsh's launch overlay lives in it), not an
            # agent's: every string naming ddflow's files would otherwise be a site.
            if p.startswith(".") and "/" in p and not p.startswith(".ddflow/"):
                roots.add(p.split("/")[0] + "/")
    return roots


def _docstrings(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = n.body[0] if n.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                out.add(id(first.value))
    return out


def _vendor_key_nodes(tree: ast.AST) -> set[int]:
    """``id()`` of the string constants that are KEYS of the module-level ``FAMILY_HINTS`` dict.

    ``FAMILY_HINTS`` maps model-name substrings to pretraining families -- a domain apart from
    the harness descriptors. A key that also names a harness ('grok' since
    DX-grok-hook-descriptor, 'claude', ...) is a model vendor, not a descriptor read, so those
    key NODES are not sites. Only the keys of that one table are exempt: the same string used
    anywhere else in the module is still a site (Bd567efa0b3).
    """
    nodes: set[int] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if isinstance(value, ast.Dict) and any(
            isinstance(t, ast.Name) and t.id == "FAMILY_HINTS" for t in targets
        ):
            for k in value.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    nodes.add(id(k))
    return nodes


_CHAIN_FIELDS = frozenset({"chain", "next_item"})
_PROGRESS_FIELDS = frozenset({"assignment", "item"})
_LANE_VIEW = "ddflow/api/lane_views.py"
_CHAIN_RECORDS = "ddflow/services/lanes/chain_records.py"
_LANES_DECLARATION = "ddflow/surfaces/declared/lanes.py"
_SESSION_DECLARATION = "ddflow/surfaces/declared/records/sessions.py"
_CHAIN_MODULES = {_LANE_VIEW, _CHAIN_RECORDS, _LANES_DECLARATION, _SESSION_DECLARATION}


def _cursor_field(fields: list[ast.expr | None], *signatures: frozenset[str]) -> set[int]:
    literal = {
        node.value: node
        for node in fields
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    cursor = literal.get("cursor")
    return (
        {id(cursor)}
        if cursor is not None and any(s <= literal.keys() for s in signatures)
        else set()
    )


def _lane_cursor_nodes(rel: str, tree: ast.AST) -> set[int]:
    """The cursor key in lane progress records and their wire shapes."""
    if rel not in _CHAIN_MODULES:
        return set()
    nodes: set[int] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Dict(keys=fields) if rel == _LANE_VIEW:
                nodes.update(_cursor_field(fields, _CHAIN_FIELDS))
            case ast.Dict(keys=fields) if rel == _CHAIN_RECORDS:
                nodes.update(_cursor_field(fields, _CHAIN_FIELDS, _PROGRESS_FIELDS))
            case ast.keyword(arg="payload", value=ast.Tuple(elts=fields)) if (
                rel == _LANES_DECLARATION
            ):
                nodes.update(_cursor_field(fields, _CHAIN_FIELDS))
            case ast.Assign(
                targets=[ast.Name(id="_ASSIGN_KEYS")], value=ast.Tuple(elts=fields)
            ) if rel == _SESSION_DECLARATION:
                nodes.update(_cursor_field(fields, _CHAIN_FIELDS))
            case ast.Call(
                func=ast.Attribute(
                    value=ast.Attribute(value=ast.Name(id="event"), attr="data"), attr="get"
                ),
                args=[ast.Constant(value="cursor") as field],
            ) if rel == _CHAIN_RECORDS:
                nodes.add(id(field))
    return nodes


def sites(
    source: str, ids: set[str], roots: set[str], skip_vendor_keys: bool = False, *, rel: str = ""
) -> list[int]:
    """Line numbers of the string constants that name an agent or sit under an agent's directory.

    With ``skip_vendor_keys``, the ``FAMILY_HINTS`` key nodes -- a different domain -- are not
    sites even when their value equals a descriptor id.
    """
    tree = ast.parse(source)
    skip = _docstrings(tree) | _lane_cursor_nodes(rel, tree)
    if skip_vendor_keys:
        skip |= _vendor_key_nodes(tree)
    found = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip:
            v = n.value
            if v in ids or any(v.startswith(r) or "/" + r in v or v == r[:-1] for r in roots):
                found.append(n.lineno)
    return found


def _module_sites(rel: str, source: str, ids: set[str], roots: set[str]) -> int:
    """The sites ddflow's detector counts in one module (``rel``, repo-relative).

    ``ddflow/config_sections/agent.py`` is scanned with the ``FAMILY_HINTS`` vendor keys
    exempted -- a domain apart from the harness descriptors (Bd567efa0b3).
    """
    return len(
        sites(
            source, ids, roots, skip_vendor_keys=(rel == "ddflow/config_sections/agent.py"), rel=rel
        )
    )


def _counts() -> dict[str, int]:
    ids = {h.id for h in HR.load()}
    roots = _roots()
    out = {}
    for f in sorted(PKG.rglob("*.py")):
        if "harnesses" in f.relative_to(PKG).parts[:1]:
            continue
        rel = f.relative_to(PKG.parent).as_posix()
        n = _module_sites(rel, f.read_text("utf-8"), ids, roots)
        if n:
            out[rel] = n
    return out


def test_no_new_agent_literal():
    counts = _counts()
    grew = {
        f: (n, BASELINE.get(f, (0, ""))[0])
        for f, n in counts.items()
        if n > BASELINE.get(f, (0, ""))[0]
    }
    assert not grew, (
        f"hard-coded agent names or harness paths (file: found, allowed): {grew}. Read the "
        "descriptor (services/harnessreg) instead of naming the agent."
    )


def test_the_baseline_only_shrinks():
    counts = _counts()
    stale = {f: (n, counts.get(f, 0)) for f, (n, _why) in BASELINE.items() if counts.get(f, 0) < n}
    assert not stale, f"lower BASELINE (file: listed, now): {stale}"


def test_every_baseline_entry_has_a_reason():
    assert all(len(why) > 15 for _n, why in BASELINE.values())


def test_the_detector_can_fail():
    ids, roots = {"claude"}, {".claude/"}
    assert sites('x = "claude"\n', ids, roots) == [1]
    assert sites('x = ".claude/settings.json"\n', ids, roots) == [1]
    assert sites('D = ".claude"\n', ids, roots) == [1]
    assert sites('D = "x/.claude"\n', ids, roots) == []  # a path component, not a root
    assert sites('"""claude"""\ndef f():\n    """.claude/x"""\n', ids, roots) == []


def test_lane_chain_cursor_fields_are_not_agent_sites():
    cases = {
        "ddflow/api/lane_views.py": 'row = {"chain": [], "cursor": None, "next_item": None}',
        "ddflow/services/lanes/chain_records.py": (
            'row = {"chain": [], "cursor": 0, "next_item": ""}\n'
            'progress = {"assignment": "A", "item": "T", "cursor": 1}\n'
            'position = event.data.get("cursor")'
        ),
        "ddflow/surfaces/declared/lanes.py": (
            'Command(payload=("lane", "chain", "cursor", "next_item"))'
        ),
        "ddflow/surfaces/declared/records/sessions.py": (
            '_ASSIGN_KEYS = ("lane", "chain", "cursor", "next_item")'
        ),
    }
    genuine_sites = '\nharness = "cursor"\nsettings = ".cursor/mcp.json"\n'
    for rel, source in cases.items():
        assert _module_sites(rel, source + genuine_sites, {"cursor"}, {".cursor/"}) == 2, rel
    assert (
        _module_sites("ddflow/unrelated.py", cases["ddflow/api/lane_views.py"], {"cursor"}, set())
        == 1
    )
    assert (
        _module_sites(
            "ddflow/services/lanes/chain_records.py", 'harnesses.get("cursor")', {"cursor"}, set()
        )
        == 1
    )
    assert (
        _module_sites(
            "ddflow/api/lane_views.py",
            'row = {"chain": [], "cursor": "cursor", "next_item": ""}',
            {"cursor"},
            set(),
        )
        == 1
    )


def test_family_hints_vendor_keys_are_not_agent_sites():
    # FAMILY_HINTS maps model-name substrings to pretraining families: a domain apart from the
    # harness descriptors. A vendor key that also names a harness ('grok' since
    # DX-grok-hook-descriptor, 'claude', ...) is a model vendor, not a descriptor read, so the
    # real detector must leave ddflow/config_sections/agent.py out of the counts (Bd567efa0b3,
    # the grok collision reddened this file 6 -> 7).
    assert "ddflow/config_sections/agent.py" not in _counts()


def test_vendor_key_outside_family_hints_is_still_a_site():
    # The FAMILY_HINTS exemption is scoped to that table's dict keys, so a bare vendor name
    # used as a descriptor read in the very module the detector specialises must still be
    # counted (Bd567efa0b3). Exercise _module_sites -- the function _counts() calls -- on the
    # real module source, and again with a planted descriptor read.
    ids = {h.id for h in HR.load()}
    assert "grok" in ids
    src = (PKG / "config_sections" / "agent.py").read_text("utf-8")
    assert _module_sites("ddflow/config_sections/agent.py", src, ids, _roots()) == 0
    planted = src + '\nCURRENT_AGENT = "grok"\n'
    assert _module_sites("ddflow/config_sections/agent.py", planted, ids, _roots()) == 1


def test_shadowed_family_hints_is_not_exempt():
    # _vendor_key_nodes is scoped to the MODULE-level FAMILY_HINTS table. A function-local
    # dict also named FAMILY_HINTS is not that vendor table, so its keys are still sites.
    ids = {h.id for h in HR.load()}
    assert "grok" in ids
    source = 'def f():\n    FAMILY_HINTS = {"grok": "x"}\n    return FAMILY_HINTS\n'
    assert sites(source, ids, _roots(), skip_vendor_keys=True) == [2]


def test_the_moved_tables_are_no_longer_agent_literal_sites():
    # The hook dialects (hookio), the known agent paths (compat_refs) and the transcript
    # root (approvals) moved to descriptor data; none of the files that held them still
    # names an agent, so the ratchet no longer counts a single site in them.
    counts = _counts()
    for gone in (
        "ddflow/services/hookio.py",
        "ddflow/services/compat_refs.py",
        "ddflow/config_sections/approvals.py",
    ):
        assert counts.get(gone, 0) == 0, gone


#: A selected `ddflow ci run` runs this file for EVERY item (B93f74bc125): it scans the whole
#: code base, so no import closure can know a change breaks it.
ALWAYS = True
