"""B5278c75c3c: wake reason and message text must not be conflated on the CLI."""

from conftest import run_cli

HINT = "free text goes in --text"


def test_b5278c75c3c_session_reason_help_points_message_text_to_text(repo):
    """The wake-kind option documents that message prose belongs to --text."""

    run_cli(repo, "init")

    code, out, err = run_cli(repo, "session", "message", "--help")

    assert code == 0, err
    assert HINT in out


def test_b5278c75c3c_session_reason_invalid_choice_points_to_text(repo):
    """An invalid wake kind gives the recipient option in the argparse refusal."""

    run_cli(repo, "init")

    code, _out, err = run_cli(
        repo,
        "session",
        "message",
        "--to",
        "other-lane",
        "--text",
        "hi",
        "--reason",
        "need a review",
    )

    assert code != 0
    assert "invalid choice" in err
    assert HINT in err
