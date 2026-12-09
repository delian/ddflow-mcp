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
        doc="The folder every temporary directory of ddflow is made in (default empty: `<project>/.ddflow/local/tmp`, git-ignored, mode 0700, one `<lane>/` subfolder per lane). ddflow's scratch trees and venvs for ci, gate scratch space and the lane launch homes live in the lane folder, and every process ddflow starts for a lane, a gate or a ci run gets `TMPDIR`, `TMP`, `TEMP`, and pytest's `PYTEST_DEBUG_TEMPROOT` set to it, so harness tool-output spill and child temp files stay under the lane root instead of the system temp directory. A relative value is relative to the project; an absolute one outside the project is the explicit opt-in to keep temporary data there. Keep it SHORT: a Unix socket path is at most 107 bytes and a deep project path makes `ddflow work tmp` and socket users refuse. Change it for the project (`ddflow config tmp.root <folder>`), for this machine (add --local), per run (DDFLOW_TMP_ROOT), or over MCP with `ddflow_configure`.",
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
        True,
        doc="Also point the package caches (`UV_CACHE_DIR`, `XDG_CACHE_HOME`) of every child at `<root>/cache`, inside the project (default true: nothing ddflow makes is outside the project). The cache is bounded by `cache_max_bytes` and emptied, never refused, when it grows past it; a cold cache needs the network once. Turn it off to keep using your own caches. Change it for the project (`ddflow config tmp.cache_in_project false`), for this machine (add --local), per run (DDFLOW_TMP_CACHE_IN_PROJECT), or over MCP with `ddflow_configure`.",
    )
    cache_max_bytes: int = knob(
        10_737_418_240,
        doc="Most bytes `<root>/cache` (the package caches `cache_in_project` moves in) may hold (default 10 GiB). Past it the cache is emptied before the next ci run or lane launch: it is regenerable, so it is never a reason to refuse work. 0 empties it every time. Change it for the project (`ddflow config tmp.cache_max_bytes 2147483648`), for this machine (add --local), per run (DDFLOW_TMP_CACHE_MAX_BYTES), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
    tests_in_project: bool = knob(
        True,
        doc="Let a gate or ci TEST command (what `[gate.<id>].command` and `[ci]` run) make its temporary files in the lane folder too, i.e. keep pytest's `tmp_path` and base temp there (default true: nothing ddflow runs writes outside the project). False keeps the `TMPDIR` the caller had for the test command. A run's directory is bounded: a green run's is removed at once, a red run's is kept by `pytest_keep` and `keep_failed_hours`. Change it for the project (`ddflow config tmp.tests_in_project false`), for this machine (add --local), per run (DDFLOW_TMP_TESTS_IN_PROJECT), or over MCP with `ddflow_configure`.",
    )
    pytest_keep: int = knob(
        1,
        doc="How many pytest run directories stay in the lane folder after a run ends, newest first (default 1). A GREEN run's own directory is always removed at once; the slots are for red or interrupted runs, so the last failure can be looked at. 0 removes a red run's directory at once too. Change it for the project (`ddflow config tmp.pytest_keep 3`), for this machine (add --local), per run (DDFLOW_TMP_PYTEST_KEEP), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
    keep_failed_hours: int = knob(
        24,
        doc="Hours a red pytest run's directory is kept (default 24), within the `pytest_keep` slots: an older one goes when the next run ends. 0 keeps none. Change it for the project (`ddflow config tmp.keep_failed_hours 72`), for this machine (add --local), per run (DDFLOW_TMP_KEEP_FAILED_HOURS), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
    spill_env: list[str] = knob(
        factory=list,
        doc="Extra environment variables a lane child gets set to its lane folder, beside `TMPDIR`, `TMP`, `TEMP` (default none): the names a harness reads for its OWN tool-output spill when it ignores the standard ones. Add a name here when `ddflow work tmp` shows spill files under the system temp. A harness descriptor field replaces this later. KNOWN LIMIT: the standard variables only relocate a harness whose runtime honours them (a Node or Python runtime does); no harness is verified or listed by default, so a default lane for a harness that ignores them is NOT reported as unisolated until you list it in `spill_env` or `spill_unrelocatable` (follow-up DX-descriptor-spill-field). Change it for the project (`ddflow config tmp.spill_env`), for this machine (add --local), or over MCP with `ddflow_configure`.",
    )
    spill_unrelocatable: list[str] = knob(
        factory=list,
        doc="Harness ids known to write tool-output spill outside the lane folder whatever the environment says (default none: an unverified harness is not listed). A listed harness still launches, with a note that its spill is NOT isolated, never a claim of project-local isolation. Change it for the project, this machine (--local), or over MCP.",
    )
    spill_globs: list[str] = knob(
        factory=lambda: ["*tool-output*"],
        doc="Name patterns of harness tool-output spill files and folders directly inside the lane folder (default `*tool-output*`, e.g. <agent>-tool-output-*). They are the ones `spill_max_bytes` bounds; they also count in the lane total and go with the folder when the lane closes.",
    )
    spill_max_bytes: int = knob(
        1_073_741_824,
        doc="Most bytes the spill files of one lane may hold (default 1 GiB). Past it the OLDEST spill files are removed at the next lane launch, ci run or gate run, until the rest fit; other files in the lane folder are never touched. 0 removes every spill file at launch.",
        check=int_at_least(0),
    )
