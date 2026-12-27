"""Long-running processes started for an item, and whether they are still running.

Three facts decide what an agent should do about a job, and none of them is in the log
by itself: is the process alive, is it the SAME process (pids are reused), and if it is
gone, how did it end. This module computes them; the log records only that a job was
started and, when someone says so, that it ended.

Launching goes through a shell that detaches the job into its own session and exits at
once. Two reasons. A child of the MCP server would become a zombie when it finished --
and a zombie answers `kill(pid, 0)` as though it were alive, so a finished job would
read as running forever. And a job in the server's process GROUP dies with a group kill
or a hang-up.

What a detached job survives, honestly (docs/guide/workflow.md has the table):

* `setsid` / `nohup` (the fallback launch) leave the session and the process group, NOT the
  cgroup. The job stays in the unit that started it (`claude-rc@<project>.service`,
  KillMode=control-group), so a stop or restart of that unit, and a stop of the user manager,
  kill it. Verified 2026-11-21: three kills, none escaped (B9b7680178f).
* A transient systemd scope of its own (`[lanes].job_unit`, `services/lanes/unit.py`) survives
  a restart of the hosting unit. It does NOT survive a reboot or a stop of the user manager
  (`systemctl stop user@UID`); only a system service with `User=` does.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..core.model import Job
from ..infra import hostinfo as H
from ..infra import proc as P

if TYPE_CHECKING:
    from .lanes.unit import UnitPlan

#: The line the launch wrapper appends when the job's command exits, so a job that
#: nobody watched still says how it ended.
EXIT_MARK = "ddflow-job-exit:"
_EXIT_RE = re.compile(rf"^{re.escape(EXIT_MARK)}\s*(-?\d+)\s*$", re.M)

#: The launcher. `$0` is the wrapped script, `$1` the log, the rest the argv prefix that puts the
#: job in a scope of its own (`systemd-run --user --scope ...`, empty for the plain launch).
#: `setsid` where it exists (a new session: no terminal hang-up and no process-group kill reaches
#: it), `nohup` where not. Neither leaves the CGROUP: only the prefix does (see the module docs).
#: The wrapper carries `WRAPPER` as an argument of its own (its `$0`), so that `_HELD` can tell it.
WRAPPER = "ddflow-job-wrapper"
_LAUNCH = (
    "if command -v setsid >/dev/null 2>&1; then S=setsid; else S=nohup; fi; "
    f'log=$1; shift; $S "$@" /bin/sh -c "$0" {WRAPPER} > "$log" 2>&1 < /dev/null & echo $!'
)

#: The first line a planned launch writes: the unit that holds the job, or `none` and why.
UNIT_MARK = "ddflow-job-unit:"
_UNIT_RE = re.compile(rf"^{re.escape(UNIT_MARK)}\s*(ddflow-job-\S+)\s*$", re.M)
#: The park record: a stop signal reached the wrapper, which wrote this before the job ended.
PARK_MARK = "ddflow-job-parked:"
_PARK_RE = re.compile(rf"^{re.escape(PARK_MARK)}\s*(.+?)\s*$", re.M)
#: How much of the log's end `logged_park` reads: the park line is bounded (`unit.RESUME_MAX`), and
#: output a surviving child writes after it must not push it out of view.
_PARK_WINDOW = 32768
#: A unit name a job wrapper may stop (its own scope): the shape `services/lanes/unit.py` makes.
_OWN_UNIT = re.compile(r"ddflow-job-[A-Za-z0-9_.-]+")


#: Does the scope still hold live work ddflow started (B6825373161)? A tmux server, which carries
#: lanes, or a nested job without a scope of its own, by the arguments a process has. They end as
#: `_LAUNCH` starts every job, `/bin/sh -c <script> WRAPPER` (in front may stand what is about to
#: become that: `setsid`, `systemd-run`), and it was exec'd so: the kernel's "forked, never exec'd"
#: flag, 0x40, is not set (a loop some wrapper left behind shares its arguments, but has the flag).
#: Or they are the launcher's own: a job forked and not exec'd yet. Whatever else is in the scope is what the stop is
#: for. A scope that this process is not in is stopped as before; one where the list, or a process
#: still there, cannot be read stays: nobody looked.
_HELD = f"""held() {{
  in=; L={shlex.quote(_LAUNCH)}
  while IFS=: read -r _ _ g; do [ "${{g##*/}}" = "$1" ] && in=$g; done < /proc/self/cgroup
  [ -n "$in" ] || return 1
  [ "$(printf 'a\\0b\\0' | grep -nzxF -e a -e b)" = 1:a2:b ] || return 0
  for at in "" /systemd /unified; do
    [ -r "/sys/fs/cgroup$at$in/cgroup.procs" ] || continue
    while read -r p; do
      [ "$p" = "$$" ] && continue
      n=; read -r n < "/proc/$p/comm" || {{ [ -d "/proc/$p" ] && return 0; continue; }}
      [ "$n" = "tmux: server" ] && return 0
      s=; read -r s < "/proc/$p/stat" || {{ [ -d "/proc/$p" ] && return 0; continue; }}
      a=$(LC_ALL=C grep -nzxF -e /bin/sh -e -c -e {WRAPPER} -e "$L" "/proc/$p/cmdline")
      [ $? -le 1 ] || {{ [ -d "/proc/$p" ] && return 0; continue; }}
      case $a in "1:/bin/sh2:-c3:$L"*) return 0 ;; esac
      set -- ${{s##*) }}
      [ $(($7 & 64)) = 0 ] || continue
      n=${{a##*-c}}; n=${{n%%:*}}
      case $a in *"$((n - 3)):/bin/sh$((n - 2)):-c$n:{WRAPPER}") return 0 ;; esac
    done < "/sys/fs/cgroup$at$in/cgroup.procs"
    return 1
  done
  return 0
}}
"""


def _teardown(plan: UnitPlan) -> str:
    """The last lines of a planned launch's script: end the job's OWN scope (PC-shared-daemon-unit).
    The exit line is already written, so what stops with the cgroup (a companion daemon the command
    started, a `setsid` helper) cannot cost the record: the LOG's exit line is the job's exit
    status, not the wrapper's own (the stop is queued without blocking, and the wrapper may be
    ended by it before its own `exit`). Nothing for the plain launch, and nothing
    for a name that is not a ddflow job scope: the name is the plan's, never a pattern. A scope that
    still holds a nested job or a lane's tmux server is left alone (`_HELD`): it goes when they do."""
    if not plan.unit or not _OWN_UNIT.fullmatch(plan.unit) or ".." in plan.unit:
        return ""
    scope = shlex.quote(plan.unit + ".scope")
    return (
        f"trap - TERM HUP\n{_HELD}"
        f"held {scope} 2>/dev/null || "
        f"systemctl --user stop --no-block {scope} >/dev/null 2>&1\n"
    )


def _wrapped(command: str) -> str:
    """The command in a SUBSHELL, then its exit code. Without the subshell a command
    that says `exit 7` leaves before the code is written, and reads as killed."""
    # The marker starts on a line of its own: after output with no trailing newline,
    # `echo` glued it mid-line, `logged_exit` (anchored at ^) missed it, and a clean
    # exit read as "killed" (cross-family critic).
    return f'(\n{command}\n)\nrc=$?; printf "\\n{EXIT_MARK} %s\\n" "$rc"; exit $rc\n'


def _wrapped_with_teardown(command: str, plan: UnitPlan) -> str:
    """`_wrapped` that ends the job's own scope after the exit line (see `_teardown`)."""
    tail = _teardown(plan)
    if not tail:
        return _wrapped(command)
    return f'(\n{command}\n)\nrc=$?; printf "\\n{EXIT_MARK} %s\\n" "$rc"\n{tail}exit $rc\n'


def _wrapped_planned(command: str, plan: UnitPlan) -> str:
    """`_wrapped` for a planned launch: the unit header line and, when `plan.park`, the park
    trap. The command runs in a background subshell the wrapper `wait`s on, so a TERM or HUP that
    reaches the wrapper (a `systemctl stop` of the scope sends it to every process in it) runs
    the trap AT ONCE, not after the command has ended: it appends the park record, passes the
    signal to the command, collects its exit code and writes the exit line. Every
    interpolated value is quoted; the resume text is data, never shell."""
    who = plan.unit or f"none ({plan.fallback or 'job_unit=' + plan.mode})"
    head = f"printf '%s %s\\n' {shlex.quote(UNIT_MARK)} {shlex.quote(who)}\n"
    if not plan.park:
        return head + _wrapped_with_teardown(command, plan)
    resume = shlex.quote(plan.resume or "ddflow job list")
    return head + (
        "park() {\n"
        f'  if [ -n "$fin" ]; then printf "\\n{EXIT_MARK} %s\\n" "$rc"; exit "$rc"; fi\n'
        f"  printf '\\n{PARK_MARK} %s by SIG%s; resume: %s\\n' "
        f'"$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" {resume}\n'
        '  if [ -n "$c" ]; then kill -TERM "$c" 2>/dev/null; wait "$c"; rc=$?; else rc=143; fi\n'
        f'  printf "\\n{EXIT_MARK} %s\\n" "$rc"; exit "$rc"\n'
        "}\n"
        "trap 'park TERM' TERM\n"
        "trap 'park HUP' HUP\n"
        f"(\n{command}\n) &\n"
        "c=$!\n"
        'wait "$c"; rc=$?; fin=1\n'
        f'printf "\\n{EXIT_MARK} %s\\n" "$rc"\n'
        f'{_teardown(plan)}exit "$rc"\n'
    )


def host() -> str:
    return H.hostname()


def proc_start(pid: int) -> str:
    """The kernel's start time for `pid`; the implementation lives in the Proc adapter."""
    return P.proc_start(pid)


def launch(command: str, cwd: Path, log: Path, plan: UnitPlan | None = None) -> int:
    """Start `command` detached, output to `log`. Returns the job's pid.

    With a `plan` (services/lanes/unit.py) the job runs in the scope it names, or in the plain
    setsid launch when the plan fell back, and the log says which; without one it is the plain
    launch exactly as before. A plan that REFUSES (`required` and no systemd) never launches."""
    log.parent.mkdir(parents=True, exist_ok=True)
    if plan is not None and plan.refusal:
        raise RuntimeError(plan.refusal)
    script = _wrapped(command) if plan is None else _wrapped_planned(command, plan)
    prefix = list(plan.argv) if plan is not None and plan.unit else []
    r = P.capture(["/bin/sh", "-c", _LAUNCH, script, str(log), *prefix], cwd=str(cwd), timeout=30)
    r.unwrap()
    pid = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if r.returncode != 0 or not pid.isdigit():
        raise RuntimeError(f"could not launch the job: {(r.stderr or r.stdout).strip()[:300]}")
    return int(pid)


@dataclass
class Status:
    #: running | exited | gone | ended | elsewhere
    state: str
    detail: str
    exit_code: int | None = None


#: `Job.role` of a detached `ddflow review`, written by `review --detach`: the job whose end means
#: a recorded round. What a command line would do is never guessed from its words, so a review
#: typed into `job run` is an ordinary job, and so is one an older ddflow detached.
REVIEW_ROLE = "review"


def alive(pid: int) -> bool:
    """Whether pid is alive, including zombie detection from the Proc adapter."""
    return P.alive(pid)


def logged_exit(log: str) -> int | None:
    """The exit code the launch wrapper wrote, if the job got that far."""
    try:
        tail = Path(log).read_bytes()[-4096:].decode("utf-8", "replace")
    except OSError:
        return None
    found = _EXIT_RE.findall(tail)
    return int(found[-1]) if found else None


def unit_of(log: str) -> str:
    """The unit a planned launch recorded in the first line of the job log, or ""."""
    try:
        with Path(log).open("rb") as f:
            head = f.read(512).decode("utf-8", "replace")
    except OSError:
        return ""
    m = _UNIT_RE.search(head)
    return m.group(1) if m else ""


def logged_park(log: str) -> str:
    """The park record the wrapper wrote when a stop signal reached it (`<time> by SIGTERM;
    resume: <command>`), or ""."""
    try:
        tail = Path(log).read_bytes()[-_PARK_WINDOW:].decode("utf-8", "replace")
    except OSError:
        return ""
    found = _PARK_RE.findall(tail)
    return found[-1] if found else ""


def _park_note(log: str) -> str:
    parked = logged_park(log)
    return f"; parked {parked}" if parked else ""


def status(job: Job) -> Status:
    """What an agent needs to know about a job RIGHT NOW."""
    if job.ended_at:
        return Status(
            "ended",
            f"ended, exit {job.exit_code}" if job.exit_code is not None else "ended",
            job.exit_code,
        )
    if not H.same_host(job.host):
        return Status("elsewhere", f"on host {job.host}; cannot be checked from here")
    if job.pid and alive(job.pid):
        if job.proc_start and proc_start(job.pid) not in ("", job.proc_start):
            code = logged_exit(job.log)
            return Status(
                "exited" if code is not None else "gone",
                f"pid {job.pid} now belongs to a DIFFERENT process; the job is not running",
                code,
            )
        unit = unit_of(job.log)
        where = f" in unit {unit} (stop: systemctl --user stop {unit}.scope)" if unit else ""
        return Status("running", f"pid {job.pid} running{where}")
    code = logged_exit(job.log)
    park = _park_note(job.log)
    if code is not None:
        return Status("exited", f"exited {code} (from its log){park}; `job end` records it", code)
    return Status("gone", f"pid {job.pid} is gone and its log records no exit: it was killed{park}")
