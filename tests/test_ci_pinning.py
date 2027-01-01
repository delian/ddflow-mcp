"""CI reproducibility: nothing the pipeline runs may float (MT-ci-self-pin).

Action refs are checked in EVERY workflow (SEC-publish-workflow-pins): a moved tag in a
job that holds publish credentials is a credential theft, not only a flaky build.

A tool fetched unpinned (`uv run --with bandit`), a `uv run` that may rewrite the lock,
an advisory audit (`|| echo`), a moving base image or a tag-pinned action each make the
same commit pass on Monday and fail on Tuesday. These tests read the workflows and the
Dockerfile as text and fail naming the offending line, so a new unpinned tool cannot slip in.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
DOCKERFILE = ROOT / "Dockerfile"


def _code_lines(path: Path) -> list[tuple[int, str]]:
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            out.append((n, stripped))
    return out


def _logical_lines(path: Path) -> list[tuple[int, str]]:
    """Shell statements: backslash continuations joined, NOT split on && / || / ;, so a
    failure-masking `|| echo` stays attached to the command it masks."""
    out: list[tuple[int, str]] = []
    pending, start = "", 0
    for n, line in _code_lines(path):
        if not pending:
            start = n
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        out.append((start, pending + line))
        pending = ""
    if pending:  # an unterminated continuation at end of input is still a statement
        out.append((start, pending.strip()))
    return out


def _logical_commands(path: Path) -> list[tuple[int, str]]:
    """Shell commands: each statement split on && and ; (not on ||)."""
    return [
        (n, seg.strip())
        for n, full in _logical_lines(path)
        for seg in re.split(r"&&|;", full)
        if seg.strip()
    ]


def test_uv_run_with_tools_carry_an_exact_version() -> None:
    bad = []
    for n, line in _logical_commands(CI):
        for spec in (q.strip("\"'") for q in re.findall(r"--with[ =](\S+)", line)):
            if not re.fullmatch(r"[A-Za-z0-9_.\[\]-]+==\d[A-Za-z0-9_.+!-]*", spec):
                bad.append(f"ci.yml:{n}: --with {spec} has no exact ==version")
    assert not bad, "\n".join(bad)


def test_uv_run_is_locked_unless_it_has_no_project() -> None:
    bad = []
    for n, line in _logical_commands(CI):
        if re.search(r"\buv (run|export|sync)\b", line) and "--no-project" not in line:
            if "--locked" not in line and "--frozen" not in line:
                bad.append(f"ci.yml:{n}: `{line}` may rewrite uv.lock (add --locked)")
    assert not bad, "\n".join(bad)


def test_lock_file_is_checked_for_drift() -> None:
    cmds = [
        full for _, full in _logical_lines(CI) if re.match(r"(run:\s*)?uv lock --check\b", full)
    ]
    assert cmds, "no `uv lock --check` command in ci.yml"
    assert not any("||" in c for c in cmds), "`uv lock --check` must block, not be masked by ||"


def _pip_audit_statements() -> list[tuple[int, str]]:
    return [
        (n, c)
        for n, c in _logical_lines(CI)
        if re.search(r"(^|\s)pip-audit\s", c) and "name:" not in c.split("pip-audit")[0]
    ]


def test_pip_audit_is_blocking() -> None:
    """Deliberately conservative: `set +e`, `set +o errexit` and any `continue-on-error` but a literal false
    are refused anywhere in ci.yml, not only around pip-audit, so no step of the pinned
    pipeline can be turned advisory by a neighbour's setting."""
    cmds = _pip_audit_statements()
    assert cmds, "no pip-audit command in ci.yml"
    bad = [f"ci.yml:{n}: pip-audit is advisory ({c})" for n, c in cmds if "||" in c]
    bad += [
        f"ci.yml:{n}: `{c}` turns errors off, so pip-audit cannot fail the job"
        for n, c in _logical_commands(CI)
        if re.match(r"set\s+\+(e\b|o\s+errexit\b)", c)
    ]
    bad += [
        f"ci.yml:{n}: `{line}` lets a failing step pass"
        for n, line in _code_lines(CI)
        if re.match(r"continue-on-error:\s*(?!false\b)", line)
    ]
    assert not bad, "\n".join(bad)


def test_pip_audit_audits_the_runtime_set_only() -> None:
    exports = [(n, c) for n, c in _logical_commands(CI) if re.search(r"\buv export\b", c)]
    assert exports, "no `uv export` feeding pip-audit in ci.yml"
    bad = [
        f"ci.yml:{n}: `{c}` must pass --no-dev (before any ||) and must not be masked by ||"
        for n, c in exports
        if "--no-dev" not in c.split("||")[0] or "||" in c
    ]
    assert not bad, "\n".join(bad)


def _action_files(root: Path = ROOT) -> list[Path]:
    """Every file that can name an action: all workflows, and local composite actions."""
    gh = root / ".github"
    found = {*gh.glob("workflows/*.yml"), *gh.glob("workflows/*.yaml")}
    found |= {*gh.rglob("action.yml"), *gh.rglob("action.yaml")}
    return sorted(found)


_PINNED_ACTION = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+@[0-9a-f]{40}")
_PINNED_IMAGE = re.compile(r"docker://\S+@sha256:[0-9a-f]{64}")
_VERSION_COMMENT = re.compile(r"#\s*v\d+(\.\d+)*\b")


def _uses_entries(node: yaml.Node | None, seen: set[int]) -> Iterator[tuple[yaml.Node, yaml.Node]]:
    """Every `uses:` entry under a YAML node, each anchored node once."""
    if node is None or id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if key.value == "uses":
                yield key, value
            yield from _uses_entries(value, seen)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            yield from _uses_entries(child, seen)


def _comment_after(text: str, at: int, scalars: list[tuple[int, int]]) -> str:
    """The YAML comment on the line of offset `at`: the first ` #` from there that is not
    inside a scalar, so a quoted value can never stand in for the version comment."""
    eol = text.find("\n", at)
    eol = len(text) if eol < 0 else eol
    for found in re.finditer(r"\s#", text[at:eol]):
        hash_at = at + found.end() - 1
        if not any(start <= hash_at < stop for start, stop in scalars):
            return text[hash_at:eol]
    return ""


def _unpinned_uses(path: Path) -> list[str]:
    """`uses:` refs of one file that can float, each as `file:line: why`.

    Allowed: `owner/repo[/path]@<40-hex>  # vN[.N.N]`, an image by digest, and a local
    `./.github/` path (the same commit, and itself scanned). The file is read by a YAML
    parser, so the ref checked is the one GitHub sees; an unreadable file is refused.
    """
    try:
        text = path.read_text(encoding="utf-8")
        documents = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
        scalars = [
            (t.start_mark.index, t.end_mark.index)
            for t in yaml.scan(text, Loader=yaml.SafeLoader)
            if isinstance(t, yaml.ScalarToken)
        ]
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        mark = getattr(e, "problem_mark", None)
        line = mark.line + 1 if mark else 1
        return [f"{path.name}:{line}: not readable YAML: {getattr(e, 'problem', None) or e}"]
    bad = []
    seen: set[int] = set()
    for document in documents:
        for key, value in _uses_entries(document, seen):
            ref = value.value if isinstance(value, yaml.ScalarNode) else ""
            local = ref.startswith("./.github/") and ".." not in ref.split("/")  # scanned
            if local or _PINNED_IMAGE.fullmatch(ref):
                continue
            where = f"{path.name}:{key.start_mark.line + 1}"
            end = value.end_mark
            if not _PINNED_ACTION.fullmatch(ref):
                bad.append(f"{where}: {ref or 'an empty uses'} is not pinned to a 40-hex sha")
            elif not _VERSION_COMMENT.match(_comment_after(text, end.index, scalars)):
                bad.append(f"{where}: {ref} has no `# vX.Y.Z` version comment")
    return bad


def test_actions_are_pinned_by_commit_sha() -> None:
    files = _action_files()
    assert {"ci.yml", "publish.yml"} <= {f.name for f in files}, files
    bad = [problem for f in files for problem in _unpinned_uses(f)]
    assert not bad, "\n".join(bad)


_SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    "line",
    [
        "- uses: actions/checkout@v5",
        "- uses: pypa/gh-action-pypi-publish@release/v1",
        "  uses: docker/login-action@v4  # v4.8.0",
        '- uses: "actions/checkout@v5"',
        "- 'uses': actions/checkout@main",
        "- {name: x, uses: actions/checkout@v5}",
        "- {uses: actions/checkout@v5, name: x} # v5",
        "- &step uses: actions/checkout@v5",
        "- !!str uses: actions/checkout@v5",
        "- {name: x, &k uses: actions/checkout@v5}",
        f"- uses: actions/checkout@{_SHA[:7]} # v5",
        f"- uses: actions/checkout@{_SHA}",
        f"- uses: actions/checkout@{_SHA}, # v5",  # block style: the comma is part of the tag
        "- uses: docker://alpine:3.20",
        "- uses: actions/checkout",
        "- uses: ./elsewhere/my-action",
        "- uses: ./.github/../tools/deploy-action",
        "- uses:",
    ],
)
def test_a_floating_action_ref_is_reported_with_file_and_line(tmp_path: Path, line: str) -> None:
    f = tmp_path / "other.yaml"
    f.write_text(f"steps:\n{line}\n", encoding="utf-8")
    problems = _unpinned_uses(f)
    assert len(problems) == 1 and problems[0].startswith("other.yaml:2: "), problems


@pytest.mark.parametrize(
    "line",
    [
        f"- uses: actions/checkout@{_SHA} # v5",
        f'  uses: "github/codeql-action/init@{_SHA}"  # v4.39.3',
        f"- uses: docker://alpine@sha256:{_SHA}{_SHA[:24]}",
        "- uses: ./.github/actions/local",
        f"- {{uses: actions/checkout@{_SHA}}} # v5.1.0",
        f"- {{name: x, uses: 'actions/checkout@{_SHA}', with: {{a: 1}}}} # v5.1.0",
        "# uses: actions/checkout@v5",
        f"- uses: actions/checkout@{_SHA} # v5, uses: actions/checkout@v4",
        """- run: 'echo "the step uses: nothing"'""",
    ],
)
def test_a_pinned_or_local_ref_is_accepted(tmp_path: Path, line: str) -> None:
    f = tmp_path / "other.yml"
    f.write_text(f"steps:\n{line}\n", encoding="utf-8")
    assert _unpinned_uses(f) == []


@pytest.mark.parametrize(
    "line",
    [
        f"steps: [{{uses: actions/checkout@{_SHA}}}, {{uses: a/b@release/v1}}] # v4",
        "steps: [{uses: ./.github/actions/local}, {uses: actions/checkout@v5}]",
    ],
)
def test_every_uses_of_a_flow_line_is_checked(tmp_path: Path, line: str) -> None:
    f = tmp_path / "other.yml"
    f.write_text(f"{line}\n", encoding="utf-8")
    problems = _unpinned_uses(f)
    assert len(problems) == 1 and problems[0].startswith("other.yml:1: "), problems


def test_a_pinned_ref_on_its_own_line_of_a_flow_mapping_is_accepted(tmp_path: Path) -> None:
    f = tmp_path / "other.yml"
    f.write_text(
        f"steps: [\n  {{name: x,\n   uses: actions/setup-python@{_SHA}, # v5\n   }}]\n",
        encoding="utf-8",
    )
    assert _unpinned_uses(f) == []


def test_a_quoted_hash_does_not_hide_a_floating_uses(tmp_path: Path) -> None:
    f = tmp_path / "other.yml"
    f.write_text('steps: [{name: "a #b", uses: a/b@v1}]\n', encoding="utf-8")
    assert len(_unpinned_uses(f)) == 1


def test_a_flow_continuation_line_may_go_on_after_the_ref(tmp_path: Path) -> None:
    f = tmp_path / "other.yml"
    f.write_text(
        f"steps: [\n  {{name: x,\n   uses: actions/setup-python@{_SHA}, with: {{a: 1}} # v5\n   }}]\n",
        encoding="utf-8",
    )
    assert _unpinned_uses(f) == []


@pytest.mark.parametrize(
    "text",
    [
        f'steps:\n- run: |\n    echo "a",\n- uses: a/b@{_SHA},latest # v4\n',
        f"steps:\n- name: x,\n  uses: a/b@{_SHA}, # v4\n",
        'steps: [{name: "a \\" # b", uses: actions/checkout@v5}]\n',
        "steps: [unclosed\n",
        "steps: \x00\n",
        f'steps:\n- {{uses: a/b@{_SHA}, name: "cache # v5"}}\n',
        f"steps: [{{uses: a/b@{_SHA}, with: {{note: ' # v5'}}}}]\n",
    ],
)
def test_neighbouring_text_never_hides_a_floating_ref(tmp_path: Path, text: str) -> None:
    f = tmp_path / "other.yml"
    f.write_text(text, encoding="utf-8")
    assert len(_unpinned_uses(f)) == 1, _unpinned_uses(f)


def test_a_quoted_hash_on_the_line_before_keeps_the_flow_ref_readable(tmp_path: Path) -> None:
    f = tmp_path / "other.yml"
    f.write_text(f'- {{name: "say #hi",\n   uses: a/b@{_SHA}}}  # v4.2.2\n', encoding="utf-8")
    assert _unpinned_uses(f) == []


def test_every_workflow_and_local_action_is_scanned(tmp_path: Path) -> None:
    names = ["workflows/a.yml", "workflows/b.yaml", "actions/x/action.yml", "other/action.yaml"]
    for name in names:
        f = tmp_path / ".github" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x: 1\n", encoding="utf-8")
    got = {f.relative_to(tmp_path / ".github").as_posix() for f in _action_files(tmp_path)}
    assert got == set(names)


def test_dockerfile_base_images_carry_a_digest() -> None:
    bad = []
    stages: set[str] = set()
    for n, line in _code_lines(DOCKERFILE):
        m = re.match(r"FROM\s+(?:--\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
        if not m:
            continue
        if (
            m.group(1) != "scratch"
            and m.group(1).lower() not in stages
            and "@sha256:" not in m.group(1)
        ):
            bad.append(f"Dockerfile:{n}: FROM {m.group(1)} has no @sha256 digest")
        if m.group(2):  # a stage name counts only AFTER its own FROM line is judged
            stages.add(m.group(2).lower())
    assert not bad, "\n".join(bad)


PUBLISH = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text("utf-8"))
#: Every test run of the release job, as it stands there. A new one is added here on purpose: the
#: whole suite, however it is written, takes far longer there than the 6 hours GitHub gives a job.
RELEASE_TESTS = [
    "uv run pytest tests/test_registry_ownership.py tests/test_registry_manifest_rules.py -q",
    "uv run pytest tests/test_scenarios.py -m slow -q --timeout=1800",
    "uv run pytest tests/compat -m slow -q --timeout=1800",
]


def _scripts(job: str) -> str:
    """What a job of the publish workflow runs, without the comments."""
    lines = [
        ln for step in PUBLISH["jobs"][job]["steps"] for ln in step.get("run", "").splitlines()
    ]
    return "\n".join(ln.strip() for ln in lines if not ln.strip().startswith("#"))


def test_the_release_job_ends_within_githubs_limit():
    """B-github-runs-whole-suite-beyond-job-limit."""
    assert [ln for ln in _scripts("verify").splitlines() if "pytest" in ln] == RELEASE_TESTS
    assert not re.search(
        r"\b(unittest|tox|nox|pre-commit)\b|ddflow (ci|gate) run", _scripts("verify")
    )
    limit = PUBLISH["jobs"]["verify"]["timeout-minutes"]
    assert limit < 360, "a hang must fail by name, before GitHub's own limit"


@pytest.mark.parametrize(
    ("job", "check"),
    [
        ("gate", "scripts/render_server_json.py --check"),
        ("gate", "scripts/release_impact.py check"),
        ("verify", "uv run ddflow version lint"),
        ("verify", "scripts/ci/build-probe.sh"),
        ("verify", "scripts/ci/upgrade-dry-run --previous-release --build-old"),
        ("pypi", 'test "$tag" = "$decl"'),
        ("pypi", "OCI identifiers not tagged"),
        ("docker", '"serverInfo"'),
    ],
)
def test_every_other_release_check_stays(job, check):
    assert check in _scripts(job)


def test_no_step_of_the_release_job_can_be_skipped_or_fail_unheard():
    for step in PUBLISH["jobs"]["verify"]["steps"]:
        assert not {"if", "continue-on-error"} & set(step), step


def test_the_suite_that_left_the_release_job_runs_before_a_push():
    """With the probe that installs the wheel, which the suite did there too."""
    hooks = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text("utf-8"))
    found = {hook["id"]: hook for repo in hooks["repos"] for hook in repo["hooks"]}
    assert hooks["default_stages"] == ["pre-push"]
    for hook, runs in (("tests", "uv run pytest tests/"), ("build-probe", "build-probe.sh")):
        assert runs in found[hook]["entry"] and "stages" not in found[hook], hook
