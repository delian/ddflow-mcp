"""The `[tmp]` section: where ddflow keeps its temporary data (TMP-root, D-project-local-tmp-2026-11-23).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _path(v: object) -> str:
    return "" if isinstance(v, str) and "\x00" not in v else "must be a folder path (or empty)"


@declare("tmp")
@dataclass
class TmpConfig:
    """Temporary data of ddflow, its gates, ci runs and lanes: inside the project, per lane."""

    root: str = knob(
        "",
        doc="The folder every temporary directory of ddflow is made in (default empty: `<project>/.ddflow/local/tmp`, git-ignored, mode 0700, one `<lane>/` subfolder per lane). ddflow's scratch trees and venvs for ci, gate scratch space and the lane launch homes live in the lane folder, and every process ddflow starts for a lane, a gate or a ci run gets `TMPDIR` and pytest's `PYTEST_DEBUG_TEMPROOT` set to it, so the system temp directory stays untouched. A relative value is relative to the project; an absolute one outside the project is the explicit opt-in to keep temporary data there. Keep it SHORT: a Unix socket path is at most 107 bytes and a deep project path makes `ddflow work tmp` and socket users refuse. Change it for the project (`ddflow config tmp.root <folder>`), for this machine (add --local), per run (DDFLOW_TMP_ROOT), or over MCP with `ddflow_configure`.",
        check=_path,
    )
    allow_system: bool = knob(
        False,
        doc="Allow the system temporary directory (default false: ddflow never picks `/tmp` itself). True restores the old behaviour when `root` is empty: scratch trees, venvs and pytest data go to the system temp directory, shared with every user and wiped by a restart. An explicit `root` already is an opt-in and needs no `allow_system`. Change it for the project (`ddflow config tmp.allow_system true`), for this machine (add --local), per run (DDFLOW_TMP_ALLOW_SYSTEM), or over MCP with `ddflow_configure`.",
    )
    max_bytes: int = knob(
        5_368_709_120,
        doc="Most bytes one lane's temporary folder may hold (default 5 GiB). A ci run, a gate run and a lane launch are refused once the folder is past it, and the refusal names the largest subfolders; `ddflow work tmp` reports size against it. 0 refuses everything that needs scratch space. Change it for the project (`ddflow config tmp.max_bytes 1073741824`), for this machine (add --local), per run (DDFLOW_TMP_MAX_BYTES), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
    cache_in_project: bool = knob(
        False,
        doc="Also point the package caches (`UV_CACHE_DIR`, `XDG_CACHE_HOME`) of every child at `<root>/cache`, inside the project (default false: the user's own caches stay warm and a cold cache needs the network). Turn it on for a sandbox that must not write outside the project. Change it for the project (`ddflow config tmp.cache_in_project true`), for this machine (add --local), per run (DDFLOW_TMP_CACHE_IN_PROJECT), or over MCP with `ddflow_configure`.",
    )
    tests_in_project: bool = knob(
        False,
        doc="Let a gate or ci TEST command (what `[gate.<id>].command` and `[ci]` run) make its temporary files in the lane folder too, i.e. keep pytest's `tmp_path` and base temp there (default false: the test command keeps the `TMPDIR` the caller had). A suite whose fixtures build projects or git repositories assumes its temp directory is NOT inside a git work tree, under a home directory or beside a `pyproject.toml`; the project's temp folder is all three. Turn it on once the suite holds up there (ddflow's own: TMP-pytest-retention); scratch trees, venvs and lane homes are in the project either way. Change it for the project (`ddflow config tmp.tests_in_project true`), for this machine (add --local), per run (DDFLOW_TMP_TESTS_IN_PROJECT), or over MCP with `ddflow_configure`.",
    )
