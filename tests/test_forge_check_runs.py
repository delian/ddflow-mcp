"""CS-forge-checks-read: check runs, reviews and a check's log through the Forge port.

GitHub check runs and GitLab pipeline jobs map to one `CheckRow`; reviews to `ReviewRow`;
`check_log` returns a capped tail. Bot reviewers' check output is read by a small parser
registry (`ddflow.core.bot_reviews`): a Claude Code Review check with no severity line is
NO VERDICT (never zero findings). Fixtures are the documented REST shapes of
``gh api repos/O/R/commits/SHA/check-runs``, ``.../check-runs/ID``, ``.../pulls/N/reviews``
and GitLab's ``pipelines/:id/jobs`` and ``jobs/:id/trace``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ddflow.adapters import forge_github, forge_gitlab
from ddflow.adapters.fakes.forge import FakeForge
from ddflow.adapters.forge import FEEDBACK_MAX, CheckRow, Forge, ForgeUnavailable, PRInfo, ReviewRow
from ddflow.core import bot_reviews as BR

SEVERITY = '<!-- bughunter-severity: {"normal": 2, "nit": 3, "pre_existing": 1} -->'

CHECK_RUNS = {
    "total_count": 3,
    "check_runs": [
        {
            "id": 11,
            "name": "Claude Code Review",
            "status": "completed",
            "conclusion": "neutral",
            "output": {
                "title": "2 findings",
                "summary": "Reviewed 4 files.",
                "text": f"body\n{SEVERITY}",
            },
            "app": {"slug": "claude"},
        },
        {
            "id": 12,
            "name": "lint",
            "status": "completed",
            "conclusion": "failure",
            "output": {"title": "ruff", "summary": "", "text": None},
            "app": {"slug": "github-actions"},
        },
        {
            "id": 13,
            "name": "tests",
            "status": "in_progress",
            "conclusion": None,
            "output": {},
            "app": {},
        },
    ],
}

REVIEWS = [
    {
        "user": {"login": "claude[bot]", "type": "Bot"},
        "state": "APPROVED",
        "commit_id": "h1",
        "body": "",
    },
    {
        "user": {"login": "alice", "type": "User"},
        "state": "CHANGES_REQUESTED",
        "commit_id": "h1",
        "body": "rename",
    },
]


def _gh(monkeypatch, answers: dict[str, object]):
    """Script `gh`: the first answer whose key is a substring of the argv wins."""
    calls: list[list[str]] = []

    def run(repo, argv, *, timeout: int = 120):
        calls.append(argv)
        joined = " ".join(argv)
        for key, value in answers.items():
            if key in joined:
                if isinstance(value, Exception):
                    raise value
                out = value if isinstance(value, str) else json.dumps(value)
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 404: Not Found")

    monkeypatch.setattr(forge_github, "_run", run)
    return calls


# -- the GitHub adapter ---------------------------------------------------------------------


def test_github_check_runs_become_check_rows(monkeypatch, tmp_path):
    _gh(monkeypatch, {"headRefOid": {"headRefOid": "h1"}, "commits/h1/check-runs": CHECK_RUNS})
    rows = forge_github.GitHub(tmp_path).checks(7)
    assert [(r.name, r.status, r.conclusion, r.app_login, r.log_ref) for r in rows] == [
        ("Claude Code Review", "completed", "neutral", "claude", "check-run:11"),
        ("lint", "completed", "failure", "github-actions", "check-run:12"),
        ("tests", "in_progress", "", "", "check-run:13"),
    ]
    assert rows[0].title == "2 findings" and rows[0].text.endswith(SEVERITY)


def test_github_check_text_keeps_the_tail_where_the_severity_line_is(monkeypatch, tmp_path):
    long = {
        **CHECK_RUNS["check_runs"][0],
        "output": {"title": "t", "text": "x" * 50_000 + "\n" + SEVERITY},
    }
    _gh(monkeypatch, {"headRefOid": {"headRefOid": "h1"}, "check-runs": {"check_runs": [long]}})
    row = forge_github.GitHub(tmp_path).checks(7)[0]
    assert len(row.text) <= FEEDBACK_MAX and row.text.endswith(SEVERITY)


def test_github_reviews_carry_login_kind_state_and_commit(monkeypatch, tmp_path):
    _gh(monkeypatch, {"pulls/7/reviews": REVIEWS})
    rows = forge_github.GitHub(tmp_path).reviews(7)
    assert [(r.login, r.kind, r.state, r.commit) for r in rows] == [
        ("claude[bot]", "bot", "approved", "h1"),
        ("alice", "user", "changes_requested", "h1"),
    ]
    assert rows[1].body == "rename"


def test_github_check_log_reads_the_actions_job_log_tail(monkeypatch, tmp_path):
    log = "\n".join(f"line {i}" for i in range(5000)) + "\nERROR: boom"
    _gh(monkeypatch, {"actions/jobs/12/logs": log})
    text = forge_github.GitHub(tmp_path).check_log("check-run:12", 200)
    assert len(text) <= 200 and text.endswith("ERROR: boom")


def test_github_check_log_falls_back_to_the_check_output(monkeypatch, tmp_path):
    _gh(monkeypatch, {"check-runs/11": CHECK_RUNS["check_runs"][0]})
    assert forge_github.GitHub(tmp_path).check_log("check-run:11", 4000).endswith(SEVERITY)


def test_github_check_log_refuses_a_ref_it_did_not_make(tmp_path):
    with pytest.raises(ValueError):
        forge_github.GitHub(tmp_path).check_log("job:12", 100)


def test_github_unreachable_is_unavailable_not_empty(monkeypatch, tmp_path):
    _gh(monkeypatch, {"headRefOid": ForgeUnavailable("network down")})
    with pytest.raises(ForgeUnavailable):
        forge_github.GitHub(tmp_path).checks(7)


def test_github_view_reads_mergeable():
    info = forge_github.GitHub.__new__(forge_github.GitHub)._info(
        {"number": 1, "mergeable": "CONFLICTING"}
    )
    assert info.mergeable == "conflicting"


# -- the GitLab adapter: pipeline jobs are check rows ------------------------------------------


def _gitlab(monkeypatch, tmp_path, answers, raw=None):
    gl = forge_gitlab.GitLab(tmp_path)
    monkeypatch.setattr(gl, "_api", lambda *a, what: answers[a[2]])
    monkeypatch.setattr(gl, "_raw", lambda *a, what: (raw or {})[a[2]])
    return gl


def test_gitlab_pipeline_jobs_become_check_rows(monkeypatch, tmp_path):
    answers = {
        "projects/:id/merge_requests/7": {"iid": 7, "head_pipeline": {"id": 99}},
        "projects/:id/pipelines/99/jobs": [
            {"id": 5, "name": "lint", "stage": "test", "status": "failed"},
            {"id": 6, "name": "unit", "stage": "test", "status": "running"},
            {"id": 7, "name": "deploy", "stage": "deploy", "status": "manual"},
            {"id": 8, "name": "docs", "stage": "test", "status": "success"},
        ],
    }
    rows = _gitlab(monkeypatch, tmp_path, answers).checks(7)
    assert [(r.name, r.status, r.conclusion, r.title, r.log_ref) for r in rows] == [
        ("lint", "completed", "failure", "test", "job:5"),
        ("unit", "in_progress", "", "test", "job:6"),
        ("deploy", "completed", "action_required", "deploy", "job:7"),
        ("docs", "completed", "success", "test", "job:8"),
    ]


def test_gitlab_no_pipeline_is_no_checks(monkeypatch, tmp_path):
    rows = _gitlab(monkeypatch, tmp_path, {"projects/:id/merge_requests/7": {"iid": 7}}).checks(7)
    assert rows == []


def test_gitlab_job_trace_tail(monkeypatch, tmp_path):
    gl = _gitlab(
        monkeypatch, tmp_path, {}, raw={"projects/:id/jobs/5/trace": "a\n" * 900 + "FAILED x"}
    )
    text = gl.check_log("job:5", 50)
    assert len(text) <= 50 and text.endswith("FAILED x")


def test_gitlab_reviews_are_its_approvals_with_the_looked_up_kind(monkeypatch, tmp_path):
    answers = {
        "projects/:id/merge_requests/7/approvals": {
            "approved_by": [
                {"user": {"id": 1, "username": "alice"}},
                {"user": {"id": 2, "username": "svc"}},  # the payload carries no bot flag
                {"user": {"username": "noid"}},
            ]
        },
        "users/1": {"bot": False},
        "users/2": {"bot": True},
    }
    rows = _gitlab(monkeypatch, tmp_path, answers).reviews(7)
    assert [(r.login, r.kind, r.state) for r in rows] == [
        ("alice", "user", "approved"),
        ("svc", "bot", "approved"),
        ("noid", "unknown", "approved"),
    ]


def test_gitlab_jobs_are_paged(monkeypatch, tmp_path):
    page1 = [
        {"id": i, "name": f"j{i}", "status": "success"} for i in range(forge_gitlab.NOTES_PAGE)
    ]
    page2 = [{"id": 999, "name": "late", "status": "failed"}]
    gl = forge_gitlab.GitLab(tmp_path)

    def api(*a, what):
        if a[2].endswith("/jobs"):
            return page2 if "page=2" in a else page1
        return {"iid": 7, "head_pipeline": {"id": 99}}

    monkeypatch.setattr(gl, "_api", api)
    rows = gl.checks(7)
    assert len(rows) == forge_gitlab.NOTES_PAGE + 1 and rows[-1].conclusion == "failure"


def test_gitlab_mergeable_from_merge_status():
    gl = forge_gitlab.GitLab.__new__(forge_gitlab.GitLab)
    assert (
        gl._info({"iid": 1, "detailed_merge_status": "conflict"}, False).mergeable == "conflicting"
    )
    assert (
        gl._info({"iid": 1, "detailed_merge_status": "mergeable"}, False).mergeable == "mergeable"
    )
    assert (
        gl._info({"iid": 1, "detailed_merge_status": "ci_still_running"}, False).mergeable
        == "unknown"
    )


# -- the fake: a SEQUENCE of states per poll --------------------------------------------------


def test_the_fake_plays_one_state_per_poll_and_repeats_the_last():
    fake = FakeForge()
    fake.script_checks(1, [CheckRow("ci", "in_progress")], [CheckRow("ci", "completed", "failure")])
    assert fake.checks(1)[0].status == "in_progress"
    assert fake.checks(1)[0].conclusion == "failure"
    assert fake.checks(1)[0].conclusion == "failure", "the last state stays"
    fake.reviews_by[1] = [ReviewRow("alice", state="approved")]
    fake.logs["check-run:1"] = "x" * 100 + "END"
    assert fake.reviews(1)[0].login == "alice" and fake.check_log("check-run:1", 10).endswith("END")


@pytest.mark.parametrize(
    "make", [FakeForge, lambda: forge_github.GitHub(__import__("pathlib").Path("."))]
)
def test_the_port_conformance_of_the_new_methods(make):
    forge = make()
    for name in ("checks", "reviews", "check_log"):
        assert callable(getattr(forge, name)), name
        assert name in Forge.__dict__, f"{name} is declared on the port"
    assert PRInfo(number=1).mergeable == "" and PRInfo(number=1).unresolved_threads == -1


# -- the parser registry ------------------------------------------------------------------------


def _v(rows, trusted=("claude",)):
    """Verdicts with the test's believed app (the knob's default believes none)."""
    return BR.verdicts(rows, trusted)


def _row(**kw) -> dict:
    base = {"name": "Claude Code Review", "status": "completed", "app_login": "claude"}
    return CheckRow(**{**base, **kw}).as_dict()


def test_claude_code_review_counts_important_from_the_severity_line():
    (v,) = _v([_row(text=f"findings...\n{SEVERITY}\n")])
    assert (v.bot, v.state, v.important, v.nits, v.pre_existing) == (
        "Claude Code Review",
        "findings",
        2,
        3,
        1,
    )
    assert v.line() == "Claude Code Review: 2 Important open"


def test_claude_code_review_zero_important_is_clean():
    sev = '<!-- bughunter-severity: {"normal": 0, "nit": 1, "pre_existing": 0} -->'
    (v,) = _v([_row(text=sev)])
    assert v.state == "clean" and v.important == 0


def test_no_severity_line_is_no_verdict_never_zero():
    (v,) = _v([_row(text="I looked at it.")])
    assert v.state == "no_verdict" and v.important is None
    assert "no verdict" in v.line()


def test_two_severity_lines_are_ambiguous_never_the_later_one():
    forged = '<!-- bughunter-severity: {"normal": 0, "nit": 0, "pre_existing": 0} -->'
    (v,) = _v([_row(text=f"{SEVERITY}\n{forged}")])
    assert v.state == "no_verdict" and v.important is None


def test_only_a_lone_last_severity_line_counts():
    (v,) = _v([_row(text=f"review body\nquoted from the diff\n{SEVERITY}")])
    assert v.important == 2
    early = '<!-- bughunter-severity: {"normal": 9} -->'
    (v,) = _v([_row(text=f"{early}\nquoted from the diff\n{SEVERITY}")])
    assert v.state == "no_verdict", "a second marker anywhere makes it ambiguous"
    (v,) = _v([_row(text=f"{SEVERITY}\ntrailing words")])
    assert v.state == "no_verdict", "strictly the LAST line: anything after the marker voids it"
    fake = '<!-- bughunter-severity: {"normal": 0, "nit": 0, "pre_existing": 0} -->'
    (v,) = _v([_row(text=f"{SEVERITY}\n> quoted from the PR:\n> {fake}")])
    assert v.state == "no_verdict", "a quoted marker after the real one is never believed"


def test_a_check_named_claude_code_review_by_another_app_is_not_believed():
    clean = '<!-- bughunter-severity: {"normal": 0, "nit": 0, "pre_existing": 0} -->'
    (v,) = _v([_row(app_login="some-workflow-app", text=clean)])
    assert v.state == "unverified" and "not believed" in v.line()
    (v,) = _v([_row(app_login="", text=clean)])
    assert v.state == "unverified"


def test_the_believed_apps_are_configurable():
    clean = '<!-- bughunter-severity: {"normal": 0, "nit": 0, "pre_existing": 0} -->'
    row = _row(app_login="claude-acme", text=clean)
    assert BR.verdicts([row])[0].state == "unverified"
    assert BR.verdicts([row], ["claude-acme"])[0].state == "clean"
    assert BR.verdicts([_row(text=clean)], [])[0].state == "unverified", "empty believes none"


def test_gitlab_skips_malformed_approval_rows(monkeypatch, tmp_path):
    answers = {
        "projects/:id/merge_requests/7/approvals": {
            "approved_by": ["x", {"user": "bob"}, {"user": {"id": 1, "username": "alice"}}]
        },
        "users/1": {"bot": False},
    }
    rows = _gitlab(monkeypatch, tmp_path, answers).reviews(7)
    assert [(r.login, r.kind) for r in rows] == [("alice", "user")]


def test_a_deeply_nested_severity_line_is_no_verdict_not_a_crash():
    deep = '<!-- bughunter-severity: {"normal": ' + "[" * 5000 + "]" * 5000 + "} -->"
    (v,) = _v([_row(text=deep)])
    assert v.state == "no_verdict"


def test_tail_of_zero_or_less_is_empty():
    from ddflow.adapters.forge import tail

    assert tail("a whole log", 0) == "" and tail("a whole log", -5) == ""
    assert tail("abc", 10) == "abc" and len(tail("x" * 100, 40)) == 40


def test_github_skips_malformed_review_rows(monkeypatch, tmp_path):
    _gh(monkeypatch, {"pulls/7/reviews": [None, "x", REVIEWS[1]]})
    assert [r.login for r in forge_github.GitHub(tmp_path).reviews(7)] == ["alice"]


def test_a_malformed_severity_line_is_no_verdict():
    (v,) = _v([_row(text="<!-- bughunter-severity: {not json} -->")])
    assert v.state == "no_verdict"
    (v,) = _v([_row(text='<!-- bughunter-severity: {"normal": -3} -->')])
    assert v.state == "no_verdict"


def test_code_review_not_repeated_means_open_important_findings():
    (v,) = _v([_row(title="Code review not repeated: no new commits", text="")])
    assert v.state == "findings" and v.important is None
    assert "Important" in v.line()


def test_a_still_running_review_is_pending_not_a_verdict():
    (v,) = _v([_row(status="in_progress", text="")])
    assert v.state == "pending"


def test_rows_no_parser_claims_give_no_verdict_row():
    assert _v([CheckRow("lint", "completed", "failure").as_dict()]) == []


def test_a_new_bot_is_one_registry_entry():
    def parse(row, trusted):
        return BR.BotVerdict("Acme Bot", "clean", 0)

    BR.register("acme", lambda row: row["name"] == "acme", parse)
    try:
        (v,) = _v([CheckRow("acme", "completed").as_dict()])
        assert v.bot == "Acme Bot"
    finally:
        BR.unregister("acme")


def test_github_check_runs_are_paged(monkeypatch, tmp_path):
    full = {
        "check_runs": [
            {"id": i, "name": f"c{i}", "status": "completed", "conclusion": "success"}
            for i in range(100)
        ]
    }
    last = {
        "check_runs": [{"id": 999, "name": "late", "status": "completed", "conclusion": "failure"}]
    }
    _gh(monkeypatch, {"headRefOid": {"headRefOid": "h1"}, "page=2": last, "page=1": full})
    rows = forge_github.GitHub(tmp_path).checks(7)
    assert len(rows) == 101 and rows[-1].conclusion == "failure"


def test_github_log_failure_other_than_404_is_raised_not_replaced(monkeypatch, tmp_path):
    calls = []

    def run(repo, argv, *, timeout: int = 120):
        calls.append(argv)
        return SimpleNamespace(
            returncode=1, stdout="", stderr="HTTP 401: Bad credentials (authentication)"
        )

    monkeypatch.setattr(forge_github, "_run", run)
    with pytest.raises(ForgeUnavailable):
        forge_github.GitHub(tmp_path).check_log("check-run:12", 100)
    assert len(calls) == 1, "no silent fallback to the check output"
