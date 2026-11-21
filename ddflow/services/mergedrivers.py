"""Merge drivers for the files every task touches (LK-baseline-merge-drivers).

Three kinds, one setup step with consent:

- UNION for sorted one-entry-per-line baselines (`[pins].baseline_globs`) and append-only
  logs (`[lease].append_only_globs`, written by `shared_files`): both sides' lines survive.
  `check_baselines` is the ratchet's verification of the union (sorted, unique, no markers).
- REGENERATE for pins and golden indexes: the existing `pinsregen` driver and post-merge hook
  of `pins_merge`, reused, never a second one.
- MERGIRAF, an opt-in evaluation for `*.py`: needs the binary and git 2.44; ddflow never
  installs it, it shows the exact lines and says unavailable when it cannot run.

`plan` shows the exact lines and writes nothing; `apply` writes them (the consent is the
caller's `--install`). `git merge-tree` honours these drivers, so the conflict probe sees what
the merge will do. Git is reached through `infra.git` only.
"""

from __future__ import annotations

import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Config
from ..core.admission import is_shared
from ..infra import git as G
from ..infra.fsio import replace_text
from . import pins_merge as PM
from . import shared_files as SF
from .pins import pin_files

MERGIRAF = "mergiraf"
#: The command git runs for the driver (mergiraf's documented setup; %P needs git 2.44).
MERGIRAF_DRIVER = "mergiraf merge --git %O %A %B -s %S -x %X -y %Y -p %P -l %L"
NEXT_CLI = "ddflow pins drivers --install"
NEXT_MCP = "ddflow_pins document=drivers install=true"
_MARK = re.compile(r"^(<{7}|={7}|>{7})( |$)", re.M)


@dataclass
class Plan:
    """What the setup would add (``attrs`` lines, ``config`` git keys) and what is missing."""

    attrs: list[str] = field(default_factory=list)
    config: dict[str, str] = field(default_factory=dict)
    unavailable: list[str] = field(default_factory=list)
    regenerate: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        """The exact text, one line each, for the consent prompt."""
        out = [f".gitattributes: {a}" for a in self.attrs]
        out += [f"git config merge.{k}: {v}" for k, v in self.config.items()]
        out += [f"pins (existing driver): {f}" for f in self.regenerate]
        out += [f"unavailable: {u}" for u in self.unavailable]
        return out

    def empty(self) -> bool:
        return not (self.attrs or self.config)


def _have(repo: Path, line: str) -> bool:
    return SF._has_line(repo, line)


def _git_version(repo: Path) -> tuple[int, int] | None:
    r = G.run(repo, "--version")
    m = re.search(r"(\d+)\.(\d+)", r.out) if r.ok else None
    return (int(m[1]), int(m[2])) if m else None


def _min_git(cfg: Config) -> tuple[int, int]:
    m = re.match(r"(\d+)\.(\d+)", cfg.pins.mergiraf_min_git.strip())
    # never below 2.44: the driver line uses %P, which older git does not know
    return max((int(m[1]), int(m[2])), (2, 44)) if m else (2, 44)


def keep_mergiraf(solved: int, total: int, min_pct: int) -> bool:
    """The evaluation's verdict: of ``total`` textual conflicts replayed, ``solved`` were
    resolved; keep it only when that is MORE than ``min_pct`` percent. No conflicts: drop."""
    return total > 0 and solved * 100 > min_pct * total


def _mergiraf_plan(repo: Path, cfg: Config, plan: Plan) -> None:
    md = cfg.pins
    have = _git_version(repo)
    need = _min_git(cfg)
    if shutil.which(MERGIRAF) is None:
        plan.unavailable.append(
            f"the `{MERGIRAF}` binary is not on PATH; ddflow installs nothing, install it yourself, then `{NEXT_CLI}` (MCP: {NEXT_MCP})"
        )
    if have is None or have < need:
        got = "unknown" if have is None else f"{have[0]}.{have[1]}"
        plan.unavailable.append(
            f"git {need[0]}.{need[1]} or later is needed for the recommended setup, found {got}; upgrade git, then `{NEXT_CLI}` (MCP: {NEXT_MCP})"
        )
    if plan.unavailable:
        return
    plan.config["mergiraf.name"] = "mergiraf"
    plan.config["mergiraf.driver"] = MERGIRAF_DRIVER
    for g in md.mergiraf_globs:
        if not _have(repo, f"{g} merge={MERGIRAF}"):
            plan.attrs.append(f"{g} merge={MERGIRAF}")


def plan(repo: Path, cfg: Config) -> Plan:
    """The lines the setup would add; nothing is written."""
    p = Plan()
    for g in cfg.pins.baseline_globs:
        line = SF.union_line(g)
        if not any(ch.isspace() for ch in g) and not _have(repo, line):
            p.attrs.append(line)
    for g in SF.committed_append_only(repo):  # apply writes these too (shared_files)
        line = SF.union_line(g)
        if not any(ch.isspace() for ch in g) and not _have(repo, line) and line not in p.attrs:
            p.attrs.append(line)
    if cfg.pins.after_merge != "off":
        p.regenerate = [PM._attr_line(repo, f) for f in pin_files(repo, cfg)]
        if p.regenerate:
            p.regenerate.append("post-merge hook running `ddflow pins regenerate --after-merge`")
    if cfg.pins.mergiraf:
        _mergiraf_plan(repo, cfg, p)
    return p


def apply(repo: Path, cfg: Config) -> list[str]:
    """Write what `plan` shows (the caller has the consent); the actions taken."""
    p = plan(repo, cfg)
    acts: list[str] = []
    attrs = Path(repo) / ".gitattributes"
    if p.attrs:
        text = attrs.read_text(encoding="utf-8") if attrs.exists() else ""
        tail = "" if not text or text.endswith("\n") else "\n"
        replace_text(attrs, text + tail + "\n".join(p.attrs) + "\n")
        acts += [f"added '{a}' to .gitattributes" for a in p.attrs]
    for key, val in p.config.items():
        if G.run(repo, "config", "--local", "--get", f"merge.{key}").out.strip() != val:
            r = G.run(repo, "config", "--local", f"merge.{key}", val)
            acts.append(
                f"set git config merge.{key}"
                if r.ok
                else f"could not set git config merge.{key}: {r.err or 'git failed'}"
            )
    acts += [f"added '{x}' to .gitattributes" for x in SF.sync_attributes(repo)]
    acts += PM.install(repo, cfg)
    return acts


def check_baselines(repo: Path, cfg: Config) -> list[str]:
    """The ratchet's check of the union: each tracked baseline file that is not sorted, has a
    repeated entry or holds a conflict marker, as a sentence naming the remedy."""
    tracked = G.git_paths(repo, "ls-files")
    if tracked is None:
        return [
            "git could not list the tracked files: the baseline check is unavailable, not passed;"
            " retry `ddflow pins drivers --check` (MCP: ddflow_pins document=drivers check=true)"
        ]
    bad: list[str] = []
    for path in tracked:
        if not is_shared(path, cfg.pins.baseline_globs):
            continue
        q = shlex.quote(
            f"./{path}"
        )  # ./ keeps a leading - or : from reading as an option or pathspec magic
        staged = G.run(
            repo, "show", f":./{path}"
        )  # ./ keeps `1:x` a path, not a stage; the blob a commit would carry
        if not staged.ok:
            bad.append(
                f"{path}: its staged content could not be read ({staged.err or 'git failed'}); the"
                " check is unavailable for it, not passed -- fix the index, then `ddflow pins"
                " drivers --check` (MCP: ddflow_pins document=drivers check=true)"
            )
            continue
        text = staged.out + "\n"
        rows = [r for r in text.splitlines() if r.strip() and not r.startswith("#")]
        if _MARK.search(text):
            bad.append(
                f"{path} has conflict markers: resolve them by hand, keep both sides' entries,"
                f" `LC_ALL=C sort -u -o {q} {q}`, `git add -- {q}`, then `ddflow pins drivers --check`"
                " (MCP: ddflow_pins document=drivers check=true)"
            )
            continue
        why = (
            "is not sorted"
            if rows != sorted(rows)
            else "repeats an entry"
            if len(rows) != len(set(rows))
            else ""
        )
        if why:
            bad.append(
                f"{path} {why} after the union merge: `LC_ALL=C sort -u -o {q} {q}`, `git add -- {q}`, then"
                " `ddflow pins drivers --check`"
                " (MCP: ddflow_pins document=drivers check=true)"
            )
    return bad


_MERGE_ATTR = re.compile(r"(?:^|\s)(merge(?:=\S+)?|-merge|!merge)(?=\s|$)")


def duplicate_merge_attributes(repo: Path) -> list[str]:
    """Each pattern the committed `.gitattributes` gives more than one merge attribute: git
    lets the last line win, so the earlier one is dead text that a reader (or a reorder)
    turns into the wrong driver. One sentence per pattern naming the lines and the remedy."""
    f = Path(repo) / ".gitattributes"
    try:
        lines = f.read_text(encoding="utf-8").splitlines() if f.is_file() else []
    except OSError:
        return []
    seen: dict[str, list[tuple[int, str]]] = {}
    for n, raw in enumerate(lines, 1):
        row = raw.strip()
        if not row or row.startswith("#"):
            continue
        if row.startswith('"') and (end := row.find('"', 1)) > 0:
            pat, rest = row[: end + 1], row[end + 1 :]
        else:
            parts = row.split(None, 1)
            pat, rest = parts[0], (parts[1] if len(parts) > 1 else "")
        for m in _MERGE_ATTR.finditer(" " + rest.strip()):
            seen.setdefault(pat, []).append((n, m[1]))
    return [
        f"{pat} has {len(rows)} merge attributes in .gitattributes ("
        + ", ".join(f"line {n}: {a}" for n, a in rows)
        + "); git applies the last, delete the others"
        for pat, rows in seen.items()
        if len(rows) > 1
    ]


def check_attributes(repo: Path, cfg: Config) -> list[str]:
    """`pins drivers --check` for the pin files: a path with two merge attributes, and what
    keeps the pinsregen driver (its git config, its attribute) from running in THIS clone or
    worktree. Empty when all is in place."""
    return duplicate_merge_attributes(repo) + PM.driver_gaps(repo, cfg)
